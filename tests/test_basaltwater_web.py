"""Tests for the target-side managed HTTPS gateway utility."""

from __future__ import annotations

import fcntl
import json
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from email.message import Message
from io import BytesIO, StringIO
import os
from pathlib import Path
import socket
import ssl
import tempfile
import unittest
import urllib.error
import urllib.response
from types import SimpleNamespace
from unittest.mock import patch

from common.service_tools import basaltwater_web, basaltwater_web_control
from lib import t3_preview
from lib.atomic_io import write_json_atomic


def _policy() -> dict[str, object]:
    return {
        "access_sources": ["192.0.2.0/24"],
        "base_url": "https://games.example:8443",
        "ca_certificate": "/var/lib/basaltwater/internal-web-pki/ca.crt",
        "certificate": "/certs/server.crt",
        "certificate_key": "/certs/server.key",
        "forward_port_max": 8499,
        "forward_port_min": 8444,
        "users": ["agent"],
        "version": 1,
    }


class TestInfraWebForwarding(unittest.TestCase):
    def setUp(self):
        self.gateway_lock = self.enterContext(
            patch.object(basaltwater_web, "_gateway_lock", side_effect=nullcontext)
        )
        self.enterContext(patch.object(basaltwater_web.os, "geteuid", return_value=0))

    def test_rejects_non_loopback_upstream(self) -> None:
        with self.assertRaisesRegex(ValueError, "loopback"):
            basaltwater_web._parse_upstream("192.0.2.10:3000")

    def test_renders_tls_websocket_forward_with_godot_headers(self) -> None:
        route = {
            "listen": 8444,
            "name": "preview",
            "owner": "agent",
            "profile": "godot",
            "target_host": "127.0.0.1",
            "target_port": 3000,
        }

        content = basaltwater_web.render_forward_nginx([route], _policy())

        self.assertIn("listen 8444 ssl", content)
        self.assertIn("proxy_pass http://127.0.0.1:3000", content)
        self.assertIn("proxy_set_header Upgrade $http_upgrade", content)
        self.assertIn("Cross-Origin-Opener-Policy \"same-origin\"", content)
        self.assertIn("Cross-Origin-Embedder-Policy \"require-corp\"", content)

    def test_policy_accepts_only_a_complete_public_name(self) -> None:
        public = {"name": "vm.mesh.example.com", "certificate": "/public/chain.pem", "certificate_key": "/public/server.key"}
        self.assertNotIn("public_name", basaltwater_web._validate_policy(_policy()))
        self.assertEqual(public, basaltwater_web._validate_policy({**_policy(), "public_name": public})["public_name"])
        for change in ({"name": "vm; include /tmp/unsafe"}, {"name": None}, {"certificate": "/public/../chain.pem"},
                       {"certificate_key": "relative"}, {"extra": "value"}):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                basaltwater_web._validate_policy({**_policy(), "public_name": {**public, **change}})

    def test_renders_validated_per_route_request_body_limit(self) -> None:
        route = {
            "listen": 8444,
            "max_body_size": "50m",
            "name": "t3code",
            "owner": "agent",
            "profile": "general",
            "target_host": "127.0.0.1",
            "target_port": 3773,
        }

        content = basaltwater_web.render_forward_nginx([route], _policy())

        self.assertIn("client_max_body_size 50m;", content)

    def test_syncthing_profile_uses_loopback_upstream_host(self) -> None:
        route = {
            "listen": 8444,
            "name": "syncthing",
            "owner": "agent",
            "profile": "syncthing",
            "target_host": "127.0.0.1",
            "target_port": 8384,
        }

        content = basaltwater_web.render_forward_nginx([route], _policy())

        self.assertIn("proxy_set_header Host $proxy_host;", content)
        self.assertIn("proxy_set_header X-Forwarded-Host $http_host;", content)

    def test_rejects_unsafe_or_unbounded_request_body_limit(self) -> None:
        for value in ("0", "2g", "50m; include /tmp/unsafe"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    basaltwater_web._validate_body_size(value, "--max-body-size")

    def test_forward_add_uses_policy_owner_and_atomic_apply(self) -> None:
        with (
            patch.object(basaltwater_web, "_load_policy", return_value=_policy()),
            patch.object(basaltwater_web, "_load_forwards", return_value=[]),
            patch.object(basaltwater_web, "_requesting_username", return_value="agent"),
            patch.object(basaltwater_web, "_select_listen_port", return_value=8444),
            patch.object(basaltwater_web, "_apply_forwards") as apply_forwards,
        ):
            result = basaltwater_web.main(
                [
                    "forward",
                    "add",
                    "preview",
                    "--to",
                    "127.0.0.1:3000",
                    "--profile",
                    "godot",
                    "--max-body-size",
                    "50M",
                    "--lock-timeout",
                    "300",
                    "--json",
                ]
            )

        self.assertEqual(result, 0)
        self.gateway_lock.assert_called_once_with(300)
        routes = apply_forwards.call_args.args[0]
        self.assertEqual(
            routes,
            [
                {
                    "listen": 8444,
                    "max_body_size": "50m",
                    "name": "preview",
                    "owner": "agent",
                    "profile": "godot",
                    "target_host": "127.0.0.1",
                    "target_port": 3000,
                }
            ],
        )

    def test_forward_open_on_headless_host_keeps_successful_json_result(self) -> None:
        with (
            patch.object(basaltwater_web, "_load_policy", return_value=_policy()),
            patch.object(basaltwater_web, "_load_forwards", return_value=[]),
            patch.object(basaltwater_web, "_requesting_username", return_value="agent"),
            patch.object(basaltwater_web, "_select_listen_port", return_value=8444),
            patch.object(basaltwater_web, "_apply_forwards") as apply,
            patch.object(basaltwater_web.shutil, "which", return_value=None),
            patch.object(basaltwater_web.subprocess, "Popen") as launch,
            redirect_stdout(StringIO()) as stdout,
            redirect_stderr(StringIO()) as stderr,
        ):
            code = basaltwater_web.main(["forward", "add", "demo", "--to", "127.0.0.1:3000", "--open", "--json"])
        self.assertEqual(code, 0)
        apply.assert_called_once()
        launch.assert_not_called()
        self.assertIn(json.loads(stdout.getvalue())["url"], stderr.getvalue())

    def test_local_browser_open_runs_as_route_owner(self) -> None:
        url = "https://games.example:8444"
        with (
            patch.object(basaltwater_web.shutil, "which", return_value="/usr/bin/xdg-open"),
            patch.object(basaltwater_web.subprocess, "Popen") as launch,
        ):
            basaltwater_web._open_url(url, "agent")
        self.assertEqual(launch.call_args.args[0], ["runuser", "-u", "agent", "--", "/usr/bin/xdg-open", url])

    def test_policy_loader_validates_forwarding_range_and_sources(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            policy_path = os.path.join(temporary_dir, "policy.json")
            with open(policy_path, "w", encoding="utf-8") as file_obj:
                json.dump(_policy(), file_obj)
            with patch.object(basaltwater_web, "POLICY_FILE", policy_path):
                loaded = basaltwater_web._load_policy()

        self.assertEqual(loaded["access_sources"], ["192.0.2.0/24"])
        self.assertEqual(loaded["forward_port_min"], 8444)

    def test_policy_rejects_invalid_protected_upstreams(self) -> None:
        for invalid in (
            [], {"03773": []}, {"80": []}, {"65536": []}, {True: []},
            {"3773": None}, {"3773": ["invalid"]},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(RuntimeError):
                basaltwater_web._validate_policy({**_policy(), "upstream_access_sources": invalid})

    def test_firewall_port_match_does_not_match_larger_port(self) -> None:
        line = "[ 1] 18444/tcp ALLOW IN Anywhere"

        self.assertFalse(basaltwater_web._ufw_rule_matches_port(line, 8444))
        self.assertTrue(basaltwater_web._ufw_rule_matches_port(line, 18444))

    def test_firewall_removes_stale_global_rule_for_protected_alias(self) -> None:
        route = {
            "listen": 8444, "name": "alias", "owner": "agent", "profile": "general",
            "target_host": "::1", "target_port": 3773,
        }
        policy = {**_policy(), "upstream_access_sources": {"3773": []}}
        numbered = (
            "Status: active\n\n"
            "[ 3] 8444/tcp ALLOW IN Anywhere # basaltwater HTTPS forward alias 8444/tcp global\n"
        )
        with (
            patch.object(basaltwater_web.shutil, "which", return_value="/usr/sbin/ufw"),
            patch.object(basaltwater_web, "_run_checked", return_value=SimpleNamespace(stdout=numbered)) as run,
            patch.object(
                basaltwater_web, "run_command",
                return_value=SimpleNamespace(returncode=0, stdout="*filter\n:INPUT DROP [0:0]\nCOMMIT\n"),
            ) as filter_table,
        ):
            basaltwater_web._reconcile_firewall([route], policy)
        self.assertEqual([call.args[0] for call in run.call_args_list], [
            ["ufw", "status", "numbered"], ["ufw", "--force", "delete", "3"],
        ])
        self.assertEqual([call.args[0] for call in filter_table.call_args_list], [
            ["iptables-save", "-t", "filter"], ["ip6tables-save", "-t", "filter"],
        ])

    def test_chain_retains_downstream_gateway_default_and_handles_cycles(self) -> None:
        alias = {
            "listen": 8444, "name": "alias", "owner": "agent", "profile": "general",
            "target_host": "127.0.0.1", "target_port": 3773,
        }
        chain = {**alias, "listen": 8445, "name": "chain", "target_port": 8444}
        policy = {
            **_policy(),
            "route_access_sources": {"chain": ["0.0.0.0/0", "::/0"]},
            "upstream_access_sources": {"3773": ["192.0.2.128/25", "2001:db8::/32"]},
        }
        self.assertEqual(set(basaltwater_web._desired_firewall_rules([alias, chain], policy)), {
            "basaltwater HTTPS forward alias 8444/tcp source 192.0.2.128/25",
            "basaltwater HTTPS forward chain 8445/tcp source 192.0.2.128/25",
        })

        cycle = {**alias, "target_port": 8445}
        loopback_only = {**policy, "route_access_sources": {"alias": []}}
        self.assertEqual(basaltwater_web._desired_firewall_rules([chain, cycle], loopback_only), {})
        self.assertEqual(basaltwater_web.render_forward_nginx([chain, cycle], loopback_only).count("deny all;"), 2)

    def test_forward_waits_for_http_readiness_before_apply(self) -> None:
        with (
            patch.object(basaltwater_web, "_load_policy", return_value=_policy()),
            patch.object(basaltwater_web, "_load_forwards", return_value=[]),
            patch.object(basaltwater_web, "_requesting_username", return_value="agent"),
            patch.object(basaltwater_web, "_select_listen_port", return_value=8444),
            patch.object(basaltwater_web, "_wait_for_upstream") as wait,
            patch.object(basaltwater_web, "_apply_forwards"),
        ):
            result = basaltwater_web.main(
                [
                    "forward",
                    "add",
                    "preview",
                    "--to",
                    "127.0.0.1:3000",
                    "--wait",
                    "10",
                    "--health",
                    "/ready",
                ]
            )

        self.assertEqual(result, 0)
        wait.assert_called_once_with("127.0.0.1", 3000, "/ready", 10.0)

    def test_client_forward_rejects_saved_host_only_policy_before_apply(self) -> None:
        policy = {**_policy(), "upstream_access_sources": {"3000": []}}
        with (
            patch.object(basaltwater_web, "_load_policy", return_value=policy),
            patch.object(basaltwater_web, "_load_forwards", return_value=[]),
            patch.object(basaltwater_web, "_load_previews", return_value=[]),
            patch.object(basaltwater_web, "_requesting_username", return_value="agent"),
            patch.object(basaltwater_web, "_port_available", return_value=True),
            patch.object(basaltwater_web, "_wait_for_upstream") as wait,
            patch.object(basaltwater_web, "_apply_forwards") as apply,
            redirect_stdout(StringIO()) as output,
        ):
            status = basaltwater_web.main([
                "forward", "add", "demo", "--to", "127.0.0.1:3000", "--wait", "30",
                "--client", "--create-only", "--json",
            ])
        result = json.loads(output.getvalue())
        self.assertEqual((status, result["issue"], result["effect"]), (1, "forward_host_only", "none"))
        wait.assert_not_called()
        apply.assert_not_called()

    def test_forward_prune_preserves_managed_preview_routes(self) -> None:
        route = {
            "listen": 8444,
            "name": "preview",
            "owner": "agent",
            "profile": "general",
            "target_host": "127.0.0.1",
            "target_port": 4173,
        }
        preview = {
            "name": "preview",
            "owner": "agent",
        }
        with (
            patch.object(basaltwater_web, "_load_policy", return_value=_policy()),
            patch.object(basaltwater_web, "_load_forwards", return_value=[route]),
            patch.object(basaltwater_web, "_load_previews", return_value=[preview]),
            patch.object(basaltwater_web, "_requesting_username", return_value="agent"),
            patch.object(basaltwater_web, "_tcp_ready", return_value=False),
            patch.object(basaltwater_web, "_apply_forwards") as apply_forwards,
        ):
            result = basaltwater_web.main(["forward", "prune", "--yes", "--json"])

        self.assertEqual(result, 0)
        apply_forwards.assert_not_called()

    def test_forward_list_reports_host_only_access_independently_of_url(self) -> None:
        route = {
            "listen": 8444, "name": "protected", "owner": "agent", "profile": "general",
            "target_host": "127.0.0.1", "target_port": 3000,
        }
        for access_policy in ({"route_access_sources": {"protected": []}}, {"access_sources": ["127.0.0.0/8", "::1"]}):
            policy = {**_policy(), "ca_certificate": None, **access_policy}
            with (
                self.subTest(access_policy=access_policy),
                patch.object(basaltwater_web, "_load_policy", return_value=policy),
                patch.object(basaltwater_web, "_load_forwards", return_value=[route]),
                patch.object(basaltwater_web, "_load_previews", return_value=[]),
                patch.object(basaltwater_web, "_tcp_ready", return_value=True),
                redirect_stdout(StringIO()) as output,
            ):
                self.assertEqual(basaltwater_web.main(["forward", "list", "--json"]), 0)
                result = json.loads(output.getvalue())["forwards"][0]
                self.assertEqual(result["url"], "https://games.example:8444/")
                self.assertIs(result["host_only"], True)
                self.assertIsNone(result["client_url"])

    def test_doctor_accepts_authenticated_forward_challenge(self) -> None:
        route = {
            "listen": 8444,
            "name": "protected",
            "owner": "agent",
            "profile": "general",
            "target_host": "127.0.0.1",
            "target_port": 3000,
        }
        account = SimpleNamespace(pw_name="agent")
        with tempfile.TemporaryDirectory() as games_root:
            with (
                patch.object(basaltwater_web, "_site_account", return_value=account),
                patch.object(basaltwater_web.static_web_publish, "SITES_ROOT", games_root),
                patch.object(basaltwater_web, "_load_policy", return_value=_policy()),
                patch.object(basaltwater_web, "_load_forwards", return_value=[route]),
                patch.object(
                    basaltwater_web,
                    "_https_headers",
                    return_value=(401, {"www-authenticate": 'Basic realm="Protected"'}),
                ),
                patch("builtins.print"),
            ):
                result = basaltwater_web.main(["doctor", "protected", "--json"])

        self.assertEqual(result, 0)

    def test_gateway_probe_checks_the_named_https_response_directly(self) -> None:
        url = "https://games.example:8444/"
        headers = Message()
        headers["Location"] = "https://login.example/"
        body = BytesIO()
        response = urllib.response.addinfourl(body, headers, url, 302)
        response.msg = "Found"
        destination = urllib.response.addinfourl(BytesIO(), Message(), headers["Location"], 200)
        destination.msg = "OK"
        with (
            patch.dict(os.environ, {"https_proxy": "http://proxy.example:3128"}, clear=True),
            patch("urllib.request.HTTPSHandler.https_open", autospec=True, side_effect=[response, destination]) as fetch,
        ):
            self.assertEqual(basaltwater_web._https_headers(url), (302, {"location": "https://login.example/"}))
        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.args[1].host, "games.example:8444")
        self.assertTrue(body.closed)

    def test_doctor_reports_vm_scope_when_tls_verification_fails(self) -> None:
        url = "https://games.example:8444/"
        with (
            patch("urllib.request.HTTPSHandler.https_open", autospec=True,
                         side_effect=urllib.error.URLError(ssl.SSLCertVerificationError("untrusted"))),
            redirect_stdout(StringIO()) as output,
        ):
            self.assertEqual(basaltwater_web._diagnose_endpoint("demo", True, url, "general"), 1)
        result = json.loads(output.getvalue())
        self.assertEqual(result["issue"], "certificate_untrusted")
        self.assertEqual(result["component"], "endpoint")
        self.assertEqual(result["network_origin"], "vm")
        self.assertEqual(result["url"], url)
        self.assertFalse(result["client_device_checked"])
        self.assertIsNone(result["status"])

    def test_doctor_keeps_the_root_response_when_the_wasm_request_fails(self) -> None:
        url = "https://games.example:8443/sites/agent/demo/"
        wasm_url = url + "index.wasm"
        headers = {
            "cross-origin-opener-policy": "same-origin", "cross-origin-embedder-policy": "require-corp",
        }
        with (
            patch.object(basaltwater_web, "_https_headers", side_effect=[(200, headers), RuntimeError("WASM timeout")]),
            redirect_stdout(StringIO()) as output,
        ):
            self.assertEqual(basaltwater_web._diagnose_endpoint("demo", True, url, "godot", wasm_url), 1)
        result = json.loads(output.getvalue())
        self.assertEqual(result["component"], "wasm")
        self.assertEqual(result["status"], 200)
        self.assertEqual(result["headers"], headers)
        self.assertEqual(result["errors"], ["WASM timeout"])

    def test_doctor_rejects_unauthorized_forward_without_challenge(self) -> None:
        route = {
            "listen": 8444,
            "name": "broken",
            "owner": "agent",
            "profile": "general",
            "target_host": "127.0.0.1",
            "target_port": 3000,
        }
        account = SimpleNamespace(pw_name="agent")
        with tempfile.TemporaryDirectory() as games_root:
            with (
                patch.object(basaltwater_web, "_site_account", return_value=account),
                patch.object(basaltwater_web.static_web_publish, "SITES_ROOT", games_root),
                patch.object(basaltwater_web, "_load_policy", return_value=_policy()),
                patch.object(basaltwater_web, "_load_forwards", return_value=[route]),
                patch.object(basaltwater_web, "_https_headers", return_value=(401, {})),
                patch("builtins.print"),
            ):
                result = basaltwater_web.main(["doctor", "broken", "--json"])

        self.assertEqual(result, 1)

    def test_forward_doctor_checks_the_named_listener_when_a_godot_site_shares_its_name(self) -> None:
        route = {
            "listen": 8444, "name": "demo", "owner": "agent", "profile": "general",
            "target_host": "127.0.0.1", "target_port": 3000,
        }
        base = "https://games.example:8443/sites/agent/demo/"
        listener = "https://localhost:8444/"
        policy = {**_policy(), "route_access_sources": {"demo": []}}
        with tempfile.TemporaryDirectory() as directory:
            site = os.path.join(directory, "agent", "demo")
            os.makedirs(site)
            basaltwater_web.static_web_publish._write_godot_profile(site)
            with (
                patch.object(basaltwater_web.static_web_publish, "SITES_ROOT", directory),
                patch.object(basaltwater_web.static_web_publish, "published_url", return_value=base),
                patch.object(basaltwater_web, "_site_account", return_value=SimpleNamespace(pw_name="agent")),
                patch.object(basaltwater_web, "_load_policy", return_value=policy),
                patch.object(basaltwater_web, "_load_forwards", return_value=[route]),
                patch.object(basaltwater_web, "_https_headers", return_value=(502, {})) as fetch,
                redirect_stdout(StringIO()) as output,
            ):
                self.assertEqual(basaltwater_web.main(["forward", "doctor", "demo", "--json"]), 1)
                fetch.assert_called_once_with(listener)
                result = json.loads(output.getvalue())
                self.assertEqual((result["url"], result["status"]), (listener, 502))
                fetch.reset_mock()
                self.assertEqual(basaltwater_web.main(["doctor", "demo", "--json"]), 1)
                self.assertEqual([call.args[0] for call in fetch.call_args_list], [base, base + "index.wasm"])


class TestInfraWebPreviews(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(basaltwater_web, "_gateway_lock", side_effect=nullcontext))
        self.enterContext(patch.object(basaltwater_web.os, "geteuid", return_value=0))

    def test_automatic_vite_command_is_loopback_only_and_strict(self) -> None:
        for declaration, script, prefix in (
            ('', None, ['npm', 'run', 'dev', '--']),
            ('pnpm@10.0.0', None, ['corepack', 'pnpm', 'run', 'dev']),
            ('yarn@4.10.0', None, ['corepack', 'yarn', 'run', 'dev']),
            ('', 'dev:web', ['npm', 'run', 'dev:web', '--']),
        ):
            with self.subTest(declaration=declaration, script=script), tempfile.TemporaryDirectory() as project:
                with open(os.path.join(project, "package.json"), "w", encoding="utf-8") as file_obj:
                    json.dump({
                        "scripts": {script or "dev": "vite"},
                        "devDependencies": {"vite": "1.0.0"},
                        "packageManager": declaration,
                    }, file_obj)

                command = basaltwater_web._automatic_preview_command(project, 4173, script=script)

                self.assertEqual(command[:8], [
                    basaltwater_web.sys.executable, "-I",
                    os.path.join(basaltwater_web.SOURCE_ROOT, "basaltwater.py"),
                    "node", "exec", "--project", project, "--",
                ])
                self.assertEqual(command[8:], [
                    *prefix, '--host', '127.0.0.1', '--port', '4173', '--strictPort',
                ])

    def test_relative_preview_executable_is_resolved_from_project(self) -> None:
        with tempfile.TemporaryDirectory() as project:
            executable = os.path.join(project, "serve-preview")
            with open(executable, "w", encoding="utf-8") as file_obj:
                file_obj.write("#!/bin/sh\n")
            os.chmod(executable, 0o755)
            account = SimpleNamespace(pw_dir="/home/agent")

            command = basaltwater_web._resolve_preview_executable(
                ["./serve-preview", "--port", "4173"],
                account,
                project,
            )

        self.assertEqual(command[0], executable)
        self.assertEqual(command[1:], ["--port", "4173"])

    def test_rendered_preview_unit_runs_as_owner_with_resource_bounds(self) -> None:
        account = SimpleNamespace(
            pw_dir="/home/agent",
            pw_gid=os.getgid(),
            pw_name="agent",
        )
        group = SimpleNamespace(gr_name="agent")
        with patch.object(basaltwater_web.grp, "getgrgid", return_value=group):
            content = basaltwater_web.render_preview_unit(
                "demo",
                account,
                "/home/agent/repos/demo",
                "/var/lib/basaltwater/internal-web-previews/agent-demo.sh",
            )

        self.assertIn("User=agent", content)
        self.assertIn("Group=agent", content)
        self.assertIn("NoNewPrivileges=true", content)
        self.assertIn("MemoryMax=1G", content)
        self.assertNotIn("WantedBy=", content)

    def test_missing_preview_dependencies_install_as_requesting_user(self) -> None:
        with tempfile.TemporaryDirectory() as project:
            with open(os.path.join(project, "package.json"), "w", encoding="utf-8") as file_obj:
                json.dump({}, file_obj)
            with open(os.path.join(project, "package-lock.json"), "w", encoding="utf-8"):
                pass
            account = SimpleNamespace(pw_dir="/home/agent", pw_name="agent")
            completed = SimpleNamespace(returncode=0)
            with (
                patch.object(basaltwater_web, "run_command", return_value=completed) as run,
            ):
                basaltwater_web._install_preview_dependencies(project, account)

        command = run.call_args.args[0]
        self.assertEqual(command[:4], ["runuser", "-u", "agent", "--"])
        self.assertIn("HOME=/home/agent", command)
        self.assertEqual(command[7:], [
            os.path.realpath(basaltwater_web.sys.executable), "-I",
            os.path.join(basaltwater_web.SOURCE_ROOT, "basaltwater.py"),
            "node", "exec", "--project", project, "--", "npm", "ci",
        ])
        self.assertEqual(
            run.call_args.kwargs["timeout"],
            basaltwater_web._PREVIEW_INSTALL_TIMEOUT_SECONDS,
        )

    def test_preview_unit_preserves_literal_paths_and_systemd_specifiers(self) -> None:
        account = SimpleNamespace(pw_dir="/home/agent%home", pw_gid=os.getgid(), pw_name="agent")
        with patch.object(basaltwater_web.grp, "getgrgid", return_value=SimpleNamespace(gr_name="agent")):
            content = basaltwater_web.render_preview_unit(
                "demo", account, '/home/agent/project with "quotes" and %n\\',
                "/var/lib/basaltwater/agent-%n.sh",
            )
        self.assertIn('WorkingDirectory=/home/agent/project with "quotes" and %%n\\/\n', content)
        self.assertIn('Environment="HOME=/home/agent%%home"\n', content)
        self.assertIn('ExecStart="/var/lib/basaltwater/agent-%%n.sh"\n', content)
        for project in ("relative/project", "/home/agent/project\nUser=root"):
            with self.subTest(project=project), self.assertRaises(ValueError):
                basaltwater_web._systemd_working_directory(project)

    def test_preview_dependency_install_timeout_is_reported(self) -> None:
        account = SimpleNamespace(pw_dir="/home/agent", pw_name="agent")
        timeout = basaltwater_web.CommandTimeoutError(
            "npm ci",
            basaltwater_web._PREVIEW_INSTALL_TIMEOUT_SECONDS,
        )
        with tempfile.TemporaryDirectory() as project:
            with open(os.path.join(project, "package.json"), "w", encoding="utf-8") as file_obj:
                json.dump({}, file_obj)
            with open(os.path.join(project, "package-lock.json"), "w", encoding="utf-8"):
                pass
            with (
                patch.object(
                    basaltwater_web,
                    "_resolve_preview_executable",
                    return_value=["/home/agent/.nvm/current/bin/npm", "ci"],
                ),
                patch.object(basaltwater_web, "run_command", side_effect=timeout),
            ):
                with self.assertRaisesRegex(RuntimeError, "exceeded 1800 seconds"):
                    basaltwater_web._install_preview_dependencies(project, account)

    def test_unsupported_automatic_preview_never_installs_dependencies(self) -> None:
        with tempfile.TemporaryDirectory() as project:
            with open(os.path.join(project, "package.json"), "w", encoding="utf-8") as file_obj:
                json.dump({"scripts": {"dev": "custom-server"}}, file_obj)
            account = SimpleNamespace(pw_uid=os.getuid(), pw_name="agent")
            with (
                patch.object(basaltwater_web, "_load_policy", return_value=_policy()),
                patch.object(basaltwater_web, "_requesting_username", return_value="agent"),
                patch.object(basaltwater_web.pwd, "getpwnam", return_value=account),
                patch.object(basaltwater_web, "_load_forwards", return_value=[]),
                patch.object(basaltwater_web, "_load_previews", return_value=[]),
                patch.object(basaltwater_web, "_select_target_port", return_value=4173),
                patch.object(basaltwater_web, "_install_preview_dependencies") as install,
                patch.object(basaltwater_web, "_write_preview_service") as start,
                patch("builtins.print"),
            ):
                self.assertEqual(basaltwater_web.main([
                    "preview", "start", "demo", "--project", project, "--json",
                ]), 2)
            install.assert_not_called()
            start.assert_not_called()

    def test_preview_start_waits_then_applies_route_and_records_state(self) -> None:
        with tempfile.TemporaryDirectory() as project:
            account = SimpleNamespace(
                pw_dir=os.path.dirname(project),
                pw_gid=os.getgid(),
                pw_name="agent",
                pw_uid=os.getuid(),
            )
            policy = {**_policy(), "route_access_sources": {"demo": []}}
            with (
                patch.object(basaltwater_web.os, "geteuid", return_value=0),
                patch.object(basaltwater_web, "_load_policy", return_value=policy),
                patch.object(basaltwater_web, "_requesting_username", return_value="agent"),
                patch.object(basaltwater_web.pwd, "getpwnam", return_value=account),
                patch.object(basaltwater_web, "_load_forwards", return_value=[]),
                patch.object(basaltwater_web, "_load_previews", return_value=[]),
                patch.object(basaltwater_web, "_select_target_port", return_value=4173),
                patch.object(basaltwater_web, "_select_listen_port", return_value=8444),
                patch.object(
                    basaltwater_web,
                    "_resolve_preview_executable",
                    return_value=["/usr/bin/true", "4173"],
                ),
                patch.object(
                    basaltwater_web,
                    "_write_preview_service",
                    return_value=("basaltwater-web-preview-agent-demo.service", "/launcher"),
                ),
                patch.object(basaltwater_web, "_wait_for_upstream") as wait,
                patch.object(basaltwater_web, "_apply_forwards") as apply_forwards,
                patch.object(basaltwater_web, "_write_preview_state") as write_state,
                redirect_stdout(StringIO()) as stdout,
            ):
                result = basaltwater_web.main(
                    [
                        "preview",
                        "start",
                        "demo",
                        "--project",
                        project,
                        "--max-body-size",
                        "129M",
                        "--json",
                        "--",
                        "/usr/bin/true",
                        "{port}",
                    ]
                )

        self.assertEqual(result, 0)
        self.assertEqual(json.loads(stdout.getvalue())["url"], "https://localhost:8444/")
        wait.assert_called_once_with("127.0.0.1", 4173, "/", 30)
        routes = apply_forwards.call_args.args[0]
        self.assertEqual(routes[0]["target_port"], 4173)
        self.assertEqual(routes[0]["listen"], 8444)
        self.assertEqual(routes[0]["max_body_size"], "129m")
        self.assertIn("client_max_body_size 129m;", basaltwater_web.render_forward_nginx(routes, _policy()))
        state = write_state.call_args.args[0]
        self.assertEqual(state[0]["unit"], "basaltwater-web-preview-agent-demo.service")
        self.assertNotIn("command", state[0])

    def test_invalid_preview_options_cannot_replace_existing_service(self) -> None:
        with tempfile.TemporaryDirectory() as project:
            package = {"scripts": {"dev": "vite", "empty": ""}, "devDependencies": {"vite": "1.0.0"}}
            with open(os.path.join(project, "package.json"), "w", encoding="utf-8") as file_obj:
                json.dump(package, file_obj)
            account = SimpleNamespace(pw_uid=os.getuid(), pw_name="agent")
            with (
                patch.object(basaltwater_web, "_load_policy", return_value=_policy()),
                patch.object(basaltwater_web, "_requesting_username", return_value="agent"),
                patch.object(basaltwater_web.pwd, "getpwnam", return_value=account),
                patch.object(basaltwater_web, "_stop_preview_record") as stop,
                patch.object(basaltwater_web, "_write_preview_service") as start,
                patch.object(basaltwater_web, "_load_forwards", return_value=[]),
                patch.object(basaltwater_web, "_load_previews", return_value=[{"name": "demo", "owner": "agent", "target_port": 4173}]),
                patch.object(basaltwater_web, "_port_available", return_value=True),
                patch("builtins.print"),
            ):
                for options in (
                    ['--max-body-size', '0'], ['--max-body-size', '2g'],
                    ['--max-body-size', '129m; include /tmp/unsafe'],
                    ['--script', 'dev:web', '--', '/usr/bin/true'],
                    ['--script', 'missing'], ['--script', ''], ['--script', 'empty'],
                    ['--script=--unsafe'], ['--script', 'dev\n'], [],
                    ['--port', 'invalid', '--', '/usr/bin/true'], ['--listen', 'invalid', '--', '/usr/bin/true'],
                    ['--', '/missing-preview-executable'], ['--'],
                ):
                    with self.subTest(options=options):
                        if not options:
                            with open(os.path.join(project, 'package-lock.json'), 'w', encoding='utf-8') as file_obj:
                                file_obj.write('{}')
                            with open(os.path.join(project, 'pnpm-lock.yaml'), 'w', encoding='utf-8') as file_obj:
                                file_obj.write('lockfileVersion: 9')
                        self.assertEqual(basaltwater_web.main([
                            "preview", "start", "demo", "--project", project,
                            "--replace", "--json", *options,
                        ]), 2)
                start.side_effect = AssertionError("The replacement service must not start")
                with patch.object(basaltwater_web._ForwardURLs, "for_forward", side_effect=ValueError("Invalid route URL")):
                    self.assertEqual(basaltwater_web.main([
                        "preview", "start", "demo", "--project", project, "--replace",
                        "--port", "4173", "--json", "--", "/usr/bin/true",
                    ]), 2)
                stop.assert_not_called()
                start.assert_not_called()

    def test_failed_replacement_readiness_reports_removed_preview(self) -> None:
        route = {"name": "demo", "owner": "agent", "target_host": "127.0.0.1", "target_port": 4173,
                 "listen": 8444, "profile": "general"}
        record = {**route, "unit": "previous.service"}
        with tempfile.TemporaryDirectory() as project:
            account = SimpleNamespace(pw_uid=os.getuid(), pw_name="agent", pw_dir=project)
            with (
                patch.object(basaltwater_web, "_load_policy", return_value=_policy()),
                patch.object(basaltwater_web, "_requesting_username", return_value="agent"),
                patch.object(basaltwater_web.pwd, "getpwnam", return_value=account),
                patch.object(basaltwater_web, "_load_forwards", return_value=[route]),
                patch.object(basaltwater_web, "_load_previews", return_value=[record]),
                patch.object(basaltwater_web, "_port_available", return_value=True) as available,
                patch.object(basaltwater_web, "_apply_forwards"),
                patch.object(basaltwater_web, "_remove_preview_service") as remove,
                patch.object(basaltwater_web, "_write_preview_state"),
                patch.object(basaltwater_web, "_write_preview_service", return_value=("replacement.service", "")) as start,
                patch.object(basaltwater_web, "_wait_for_upstream", side_effect=TimeoutError("Preview was not ready")),
                redirect_stdout(output := StringIO()),
            ):
                code = basaltwater_web.main(["preview", "start", "demo", "--project", project, "--replace",
                                            "--port", "4173", "--json", "--", "/usr/bin/true", ""])
        self.assertEqual(code, 124)
        self.assertEqual(json.loads(output.getvalue()), {"schema_version": 1, "ok": False,
            "issue": "wait_timeout", "error": "Preview was not ready", "stage": "readiness",
            "effect": "partial", "name": "demo", "previous_preview_removed": True})
        available.assert_called_once_with(4173)
        self.assertEqual(start.call_args.args[-2:], ([os.path.realpath("/usr/bin/true"), ""], 4173))
        self.assertEqual([call.args[0]["unit"] for call in remove.call_args_list], ["previous.service", "replacement.service"])

    def test_preview_stop_removes_route_service_and_state(self) -> None:
        record = {
            "created_at": "2026-01-01T00:00:00Z",
            "health": "/",
            "listen": 8444,
            "name": "demo",
            "owner": "agent",
            "profile": "general",
            "project": "/home/agent/demo",
            "target_host": "127.0.0.1",
            "target_port": 4173,
            "unit": "basaltwater-web-preview-agent-demo.service",
        }
        route = {
            "listen": 8444,
            "name": "demo",
            "owner": "agent",
            "profile": "general",
            "target_host": "127.0.0.1",
            "target_port": 4173,
        }
        with (
            patch.object(basaltwater_web.os, "geteuid", return_value=0),
            patch.object(basaltwater_web, "_load_policy", return_value=_policy()),
            patch.object(basaltwater_web, "_requesting_username", return_value="agent"),
            patch.object(basaltwater_web, "_load_forwards", return_value=[route]),
            patch.object(basaltwater_web, "_load_previews", return_value=[record]),
            patch.object(basaltwater_web, "_apply_forwards") as apply_forwards,
            patch.object(basaltwater_web, "_remove_preview_service") as remove_service,
            patch.object(basaltwater_web, "_write_preview_state") as write_state,
        ):
            result = basaltwater_web.main(["preview", "stop", "demo", "--json"])

        self.assertEqual(result, 0)
        apply_forwards.assert_called_once_with([], _policy())
        remove_service.assert_called_once_with(record)
        write_state.assert_called_once_with([])


class TestManagedPreviewCommands(unittest.TestCase):
    def setUp(self) -> None:
        project = self.enterContext(tempfile.TemporaryDirectory())
        self.record = {
            "created_at": "2026-01-01T00:00:00Z", "health": "/ready",
            "listen": 8444, "name": "demo", "owner": "agent", "profile": "general",
            "project": project, "target_host": "127.0.0.1", "target_port": 4173,
            "unit": "basaltwater-web-preview-agent-demo.service",
        }
        self.route = {key: self.record[key] for key in (
            "listen", "name", "owner", "profile", "target_host", "target_port",
        )}
        self.route["max_body_size"] = "129m"
        self.enterContext(patch.object(basaltwater_web, "_gateway_lock", side_effect=nullcontext))
        self.enterContext(patch.object(basaltwater_web.os, "geteuid", return_value=0))
        self.enterContext(patch.object(basaltwater_web, "_load_policy", return_value=_policy()))
        self.enterContext(patch.object(basaltwater_web, "_requesting_username", return_value="agent"))
        self.account = SimpleNamespace(
            pw_uid=os.getuid(), pw_name="agent", pw_dir=self.enterContext(tempfile.TemporaryDirectory()),
        )
        self.enterContext(patch.object(basaltwater_web.pwd, "getpwnam", return_value=self.account))
        self.enterContext(patch.object(basaltwater_web.pwd, "getpwuid", return_value=self.account))
        self.previews = self.enterContext(patch.object(basaltwater_web, "_load_previews", return_value=[self.record]))
        self.routes = self.enterContext(patch.object(basaltwater_web, "_load_forwards", return_value=[self.route]))
        self.run = self.enterContext(patch.object(basaltwater_web, "_run_checked"))
        self.wait = self.enterContext(patch.object(basaltwater_web, "_wait_for_upstream"))
        self.active = self.enterContext(patch.object(basaltwater_web, "_preview_active", return_value=True))
        self.apply = self.enterContext(patch.object(basaltwater_web, "_apply_forwards"))
        self.write = self.enterContext(patch.object(basaltwater_web, "_write_preview_state"))
        self.remove = self.enterContext(patch.object(basaltwater_web, "_remove_preview_service"))
        self.https = self.enterContext(patch.object(basaltwater_web, "_https_headers", return_value=(204, {})))
        self.build_report = Path(self.account.pw_dir) / ".local/state/basaltwater/preview-builds/demo.json"

    def restart(self, *extra: str) -> tuple[int, dict[str, object]]:
        output = StringIO()
        with redirect_stdout(output):
            result = basaltwater_web.main(["preview", "restart", "demo", "--json", *extra])
        self.apply.assert_not_called()
        self.write.assert_not_called()
        self.remove.assert_not_called()
        return result, json.loads(output.getvalue())

    def preview_status(self) -> tuple[int, dict[str, object]]:
        with redirect_stdout(StringIO()) as output:
            status = basaltwater_web.main(["preview", "status", "demo", "--json"])
        self.run.assert_not_called()
        self.apply.assert_not_called()
        self.write.assert_not_called()
        self.remove.assert_not_called()
        return status, json.loads(output.getvalue())

    def write_build(self, **updates) -> dict[str, object]:
        self.build_report.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.build_report.parent.chmod(0o700)
        report = {"version": 1, "project": self.record["project"], "last_success_at": "2026-01-01T01:02:03Z",
                  "latest_error": {"at": "2026-01-01T01:02:04.001Z", "message": "Bundling failed"}, **updates}
        write_json_atomic(str(self.build_report), report)
        return report

    def test_status_reports_route_health_without_inventing_build_evidence(self) -> None:
        policy = {**_policy(), "route_access_sources": {"demo": []}}
        with patch.object(basaltwater_web, "_load_policy", return_value=policy):
            status, result = self.preview_status()
        self.assertEqual(status, 0)
        self.assertEqual(result["project"], self.record["project"])
        self.assertEqual(result["url"], "https://localhost:8444/")
        self.assertEqual(result["https"], {"ok": True, "status": 204})
        self.assertEqual(result["build"], {"status": "not-reported", "report": str(self.build_report),
                                          "last_success_at": None, "latest_error": None})
        self.https.assert_called_once_with("https://localhost:8444/ready")

    def test_status_retains_last_success_and_error_across_rebuilds(self) -> None:
        report = self.write_build()
        status, result = self.preview_status()
        self.assertEqual(status, 1)
        self.assertTrue(result["https"]["ok"])
        self.assertEqual(result["build"]["status"], "failed")
        self.assertEqual(result["build"]["last_success_at"], report["last_success_at"])
        self.assertEqual(result["build"]["latest_error"], report["latest_error"])

        report = self.write_build(last_success_at="2026-01-01T01:02:04.002+00:00")
        status, result = self.preview_status()
        self.assertEqual(status, 0)
        self.assertEqual(result["build"]["status"], "succeeded")
        self.assertEqual(result["build"]["last_success_at"], report["last_success_at"])
        self.assertEqual(result["build"]["latest_error"], report["latest_error"])

    def test_status_reports_missing_checkout_even_if_the_route_responds(self) -> None:
        self.record["project"] = os.path.join(str(self.record["project"]), "missing")
        self.write_build(latest_error=None)
        status, result = self.preview_status()
        self.assertEqual(status, 1)
        self.assertTrue(result["https"]["ok"])
        self.assertEqual(result["build"]["status"], "succeeded")
        self.assertIn("real directory", result["checkout_error"])

    def test_status_reports_invalid_or_foreign_builds_without_discarding_https_health(self) -> None:
        for updates, expected in (
            ({"project": "/another/checkout"}, "different checkout"),
            ({"last_success_at": "2026-01-01T01:02:03"}, "ISO 8601 UTC"),
            ({"latest_error": {"at": "2026-01-01T01:02:04Z", "message": "secret\nline"}}, "single printable line"),
        ):
            with self.subTest(updates=updates):
                self.write_build(**updates)
                status, result = self.preview_status()
                self.assertEqual(status, 1)
                self.assertTrue(result["https"]["ok"])
                self.assertEqual(result["build"]["status"], "unavailable")
                self.assertIn(expected, result["build"]["error"])
                self.assertIsNone(result["build"]["latest_error"])

        self.write_build()
        self.build_report.chmod(0o644)
        status, result = self.preview_status()
        self.assertEqual(status, 1)
        self.assertIn("private", result["build"]["error"])
        self.assertIsNone(result["build"]["latest_error"])

    def test_status_skips_probe_of_drifted_routes_and_refuses_other_owners(self) -> None:
        self.routes.return_value = [{**self.route, "target_port": 4174}]
        self.write_build(latest_error=None)
        status, result = self.preview_status()
        self.assertEqual(status, 1)
        self.assertIsNone(result["url"])
        self.assertIn("no longer matches", result["https"]["error"])
        self.assertEqual(result["build"]["status"], "succeeded")
        self.https.assert_not_called()

        self.previews.return_value = [{**self.record, "owner": "other"}]
        with patch.object(basaltwater_web, "_preview_build_status") as build:
            status, result = self.preview_status()
        self.assertEqual(status, 1)
        self.assertIn("does not exist", result["error"])
        build.assert_not_called()
        self.https.assert_not_called()

    def test_restart_reuses_command_ports_health_and_upload_policy(self) -> None:
        previous_record, previous_route = dict(self.record), dict(self.route)
        status, result = self.restart("--wait", "45")
        self.assertEqual(status, 0)
        self.assertTrue(result["ok"])
        self.assertEqual(result["url"], "https://games.example:8444/")
        self.run.assert_called_once_with(
            ["systemctl", "restart", self.record["unit"]], "Restarting live preview",
        )
        self.wait.assert_called_once_with("127.0.0.1", 4173, "/ready", 45)
        self.active.assert_called_once_with(self.record["unit"])
        self.assertEqual(self.record, previous_record)
        self.assertEqual(self.route, previous_route)

    def test_preview_commands_report_the_same_loopback_only_listener(self) -> None:
        policy = {**_policy(), "route_access_sources": {"demo": []}}
        url = "https://localhost:8444/"
        site_root = Path(self.account.pw_dir) / "sites"
        (site_root / self.account.pw_name).mkdir(parents=True)
        with patch.object(basaltwater_web, "_load_policy", return_value=policy):
            status, result = self.preview_status()
            self.assertEqual((status, result["url"]), (0, url))
            with (
                patch.object(basaltwater_web, "_site_account", return_value=self.account),
                patch.object(basaltwater_web.static_web_publish, "SITES_ROOT", str(site_root)),
                redirect_stdout(StringIO()) as stdout,
            ):
                self.assertEqual(basaltwater_web.main(["routes", "--project", self.record["project"], "--json"]), 0)
            route, = json.loads(stdout.getvalue())["routes"]
            self.assertEqual(route["url"], url)
            self.assertIsNone(route["client_url"])
            status, result = self.restart()
            self.assertEqual((status, result["url"]), (0, url))
            with redirect_stdout(StringIO()) as stdout:
                self.assertEqual(basaltwater_web.main(["preview", "list", "--json"]), 0)
            self.assertEqual(json.loads(stdout.getvalue())["previews"][0]["url"], url)
            with redirect_stdout(StringIO()) as stdout:
                self.assertEqual(basaltwater_web.main(["preview", "url", "demo"]), 0)
            self.assertEqual(stdout.getvalue().strip(), url)

    def test_restart_refuses_another_owners_service(self) -> None:
        self.previews.return_value = [{**self.record, "owner": "other"}]
        status, result = self.restart()
        self.assertEqual(status, 1)
        self.assertIn("does not exist", result["error"])
        self.run.assert_not_called()

    def test_missing_or_changed_route_prevents_service_restart(self) -> None:
        for change in (None, {"owner": "other"}, {"listen": 8445}, {"target_port": 4174}, {"profile": "godot"}):
            with self.subTest(change=change):
                self.routes.return_value = [] if change is None else [{**self.route, **change}]
                self.assertEqual(self.restart()[0], 1)
                self.run.assert_not_called()

    def test_preview_list_and_url_never_advertise_a_missing_or_drifted_listener(self) -> None:
        for routes, message in (
            ([], "No HTTPS forward"),
            ([{**self.route, "target_port": 4174}], "no longer matches"),
        ):
            with self.subTest(routes=routes):
                self.routes.return_value = routes
                with redirect_stdout(StringIO()) as output:
                    self.assertEqual(basaltwater_web.main(["preview", "list", "--json"]), 0)
                self.assertIsNone(json.loads(output.getvalue())["previews"][0]["url"])
                with redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors:
                    self.assertEqual(basaltwater_web.main(["preview", "url", "demo"]), 1)
                self.assertEqual(output.getvalue(), "")
                self.assertIn(message, errors.getvalue())

    def test_project_must_still_exist_and_belong_to_requesting_user(self) -> None:
        self.account.pw_uid += 1
        self.assertEqual(self.restart()[0], 2)
        self.account.pw_uid -= 1
        self.record["project"] = os.path.join(str(self.record["project"]), "missing")
        self.assertEqual(self.restart()[0], 2)
        self.run.assert_not_called()

    def test_restart_failure_keeps_route_and_reports_failure(self) -> None:
        self.run.side_effect = RuntimeError("restart timed out")
        status, result = self.restart()
        self.assertEqual(status, 1)
        self.assertIn("restart timed out", result["error"])
        self.wait.assert_not_called()

    def test_readiness_failure_keeps_route_and_reports_failure(self) -> None:
        self.wait.side_effect = RuntimeError("HTTP readiness timed out")
        status, result = self.restart()
        self.assertEqual(status, 1)
        self.assertIn("HTTP readiness", result["error"])
        self.active.assert_not_called()

    def test_http_response_is_insufficient_when_service_has_exited(self) -> None:
        self.active.return_value = False
        status, result = self.restart()
        self.assertEqual(status, 1)
        self.assertIn("preview logs demo", result["error"])

    def test_invalid_wait_never_restarts_service(self) -> None:
        for wait in ("0", "301", "nan", "inf"):
            with self.subTest(wait=wait):
                self.assertEqual(self.restart("--wait", wait)[0], 2)
        self.run.assert_not_called()


class TestManagedRouteInventory(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.project = root / "checkout"
        self.project.mkdir()
        self.other_project = root / "worktree" / "checkout"
        self.other_project.mkdir(parents=True)
        site_root = root / "sites"
        (site_root / "agent" / "demo").mkdir(parents=True)
        (site_root / "other" / "foreign").mkdir(parents=True)
        base = root / "base-url"
        base.write_text("https://games.example:8443\n", encoding="utf-8")
        self.enterContext(patch.object(basaltwater_web.static_web_publish, "SITES_ROOT", str(site_root)))
        self.enterContext(patch.object(basaltwater_web.static_web_publish, "BASE_URL_FILE", str(base)))
        self.enterContext(patch.object(basaltwater_web.os, "geteuid", return_value=1000))
        account = SimpleNamespace(pw_uid=os.getuid(), pw_name="agent", pw_dir=str(root))
        self.enterContext(patch.object(basaltwater_web, "_site_account", return_value=account))
        policy = {**_policy(), "ca_certificate": None, "route_access_sources": {"private": []}}
        self.enterContext(patch.object(basaltwater_web, "_load_policy", return_value=policy))
        self.route = {
            "name": "demo", "listen": 8444, "owner": "agent", "profile": "general",
            "target_host": "127.0.0.1", "target_port": 4173,
        }
        self.routes = self.enterContext(patch.object(basaltwater_web, "_load_forwards", return_value=[
            self.route,
            {**self.route, "name": "private", "listen": 8445, "target_port": 4174},
            {**self.route, "name": "foreign", "listen": 8446, "owner": "other", "target_port": 4175},
        ]))
        self.enterContext(patch.object(basaltwater_web, "_load_previews", return_value=[
            {**self.route, "project": str(self.project)},
            {**self.route, "name": "missing", "listen": 8447, "project": str(self.other_project), "target_port": 4176},
        ]))
        self.tcp = self.enterContext(patch.object(basaltwater_web, "_tcp_ready"))
        self.https = self.enterContext(patch.object(basaltwater_web, "_https_headers"))
        self.control = self.enterContext(patch.object(basaltwater_web_control, "request"))

    def inventory(self, *extra: str) -> list[dict[str, object]]:
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(basaltwater_web.main(["routes", "--json", *extra]), 0)
        self.control.assert_not_called()
        self.tcp.assert_not_called()
        self.https.assert_not_called()
        return json.loads(output.getvalue())["routes"]

    def test_inventory_keeps_site_and_preview_separate_and_joins_their_live_listener_once(self) -> None:
        routes = self.inventory()
        self.assertEqual([(route["kind"], route["name"]) for route in routes], [
            ("forward", "private"), ("preview", "demo"), ("preview", "missing"), ("site", "demo"),
        ])
        self.assertEqual(routes[0]["url"], "https://games.example:8445/")
        self.assertIsNone(routes[0]["client_url"])
        self.assertEqual(routes[1]["client_url"], "https://games.example:8444/")
        self.assertEqual(routes[1]["project"], str(self.project))
        self.assertIsNone(routes[2]["url"])
        self.assertEqual(routes[3]["client_url"], "https://games.example:8443/sites/agent/demo/")

    def test_project_filter_does_not_infer_ownership_from_a_name_or_drifted_listener(self) -> None:
        self.routes.return_value = [{**self.route, "target_port": 4178}]
        project_routes = self.inventory("--project", str(self.project))
        self.assertEqual([route["name"] for route in project_routes], ["demo"])
        self.assertIsNone(project_routes[0]["url"])
        other_routes = self.inventory("--project", str(self.other_project))
        self.assertEqual([route["name"] for route in other_routes], ["missing"])
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(basaltwater_web.main(["routes"]), 0)
        self.assertIn("preview\tdemo\tURL unavailable", output.getvalue())

    def test_project_filter_matches_recorded_sites_and_linked_forwards_without_guessing(self) -> None:
        from lib import static_publication

        site_dir = Path(basaltwater_web.static_web_publish.SITES_ROOT) / "agent" / "demo"
        (site_dir / "index.html").write_text("demo", encoding="utf-8")
        static_publication.write_receipt(
            str(site_dir), str(self.project), output="dist", published_at="2026-01-01T00:00:00Z", built=True,
            publish={"profile": "static", "no_build": False, "output": "dist", "build_script": "build", "no_install": False},
        )
        linked_forward = {
            **self.route, "name": "api", "listen": 8445, "target_port": 4174,
            "project": str(self.project), "user_unit": "api-dev.service",
        }
        unlinked_same_name = {**self.route, "name": "project", "listen": 8448, "target_port": 4179}
        self.routes.return_value = [self.route, linked_forward, unlinked_same_name]
        project_routes = self.inventory("--project", str(self.project))
        self.assertEqual([(route["kind"], route["name"]) for route in project_routes], [
            ("forward", "api"), ("preview", "demo"), ("site", "demo"),
        ])
        self.assertEqual(project_routes[0]["user_unit"], "api-dev.service")
        self.assertEqual(project_routes[0]["project"], str(self.project))
        self.assertEqual(project_routes[2]["project"], str(self.project))
        self.assertTrue(project_routes[2]["refresh_ready"])
        other_routes = self.inventory("--project", str(self.other_project))
        self.assertEqual([(route["kind"], route["name"]) for route in other_routes], [("preview", "missing")])


class TestPreviewResolution(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(basaltwater_web.os, "geteuid", return_value=1000))
        self.enterContext(patch.object(basaltwater_web, "_load_policy", return_value=_policy()))
        self.enterContext(patch.object(basaltwater_web, "_requesting_username", return_value="agent"))
        self.route = {
            "listen": 8444, "name": "game", "owner": "agent", "profile": "general",
            "target_host": "127.0.0.1", "target_port": 8080,
        }
        self.routes = self.enterContext(patch.object(
            basaltwater_web, "_load_forwards", return_value=[self.route],
        ))
        self.previews = self.enterContext(patch.object(basaltwater_web, "_load_previews", return_value=[]))
        self.loopback = self.enterContext(patch.object(basaltwater_web, "open_loopback"))
        response = self.loopback.return_value.__enter__.return_value
        response.status = 200
        response.headers = {}
        self.https = self.enterContext(patch.object(
            basaltwater_web, "_https_headers", return_value=(200, {}),
        ))
        self.apply = self.enterContext(patch.object(basaltwater_web, "_apply_forwards"))
        self.control = self.enterContext(patch.object(basaltwater_web_control, "request"))

    def resolve(self, *extra: str) -> tuple[int, dict[str, object]]:
        output = StringIO()
        with redirect_stdout(output):
            status = basaltwater_web.main(["preview", "resolve", "--port", "8080", "--json", *extra])
        self.apply.assert_not_called()
        self.control.assert_not_called()
        return status, json.loads(output.getvalue())

    def test_owned_forward_resolves_to_exact_t3_navigation(self) -> None:
        status, result = self.resolve()
        self.assertEqual(status, 0)
        self.assertTrue(result["ok"])
        self.assertEqual(result["navigation"], {"url": "https://games.example:8444/"})
        self.assertEqual(result["upstream_url"], "http://127.0.0.1:8080/")
        self.assertEqual(result["network_origin"], "command_host")
        self.assertIsNone(result["remediation_argv"])
        self.loopback.assert_not_called()

    def test_t3_environment_port_resolves_without_gateway_policy(self) -> None:
        with (
            patch.object(basaltwater_web, "_load_policy") as policy,
            patch.object(t3_preview.socket, "create_connection") as connect,
            patch.object(t3_preview, "_upstream_headers", return_value=(200, {})) as upstream,
        ):
            connect.side_effect = [ConnectionRefusedError("IPv4 refused"), connect.return_value]
            status, result = self.resolve("--route", "t3", "--path", "/app/")
        self.assertEqual(status, 0)
        self.assertEqual(result["upstream_url"], "http://[::1]:8080/app/")
        self.assertEqual(result["navigation"], {"target": {"kind": "environment-port", "port": 8080, "path": "/app/"}})
        upstream.assert_called_once_with(connect.return_value, 8080, "http", "/app/")
        policy.assert_not_called()
        self.routes.assert_not_called()
        self.https.assert_not_called()

    def test_incompatible_options_and_invalid_paths_do_not_probe(self) -> None:
        for option in (
            ("--protocol", "https"), ("--path", "//other.example/"), ("--path", "/\\other.example/"),
            ("--path", "/app\n"), ("--route", "t3", "--client"), ("--route", "t3", "--forward", "game"),
        ):
            with self.subTest(option=option):
                status, result = self.resolve(*option)
                self.assertEqual(status, 2)
                self.assertEqual(result["issue"], "invalid_input")
                self.assertIsNone(result["navigation"])
        self.loopback.assert_not_called()
        self.https.assert_not_called()

    def test_gateway_checks_path_and_query_and_preserves_navigation_fragment(self) -> None:
        status, result = self.resolve("--client", "--path", "/test flight/?mode=review#step-2")
        path = "/test%20flight/?mode=review"
        address = f"https://games.example:8444{path}"
        self.assertEqual(status, 0)
        self.assertEqual(result["navigation"], {"url": address + "#step-2"})
        self.assertEqual(result["client_url"], result["navigation"]["url"])
        self.loopback.assert_not_called()
        self.https.assert_called_once_with(address)

    def test_gateway_probe_allows_apps_that_require_the_forwarded_host(self) -> None:
        self.loopback.side_effect = urllib.error.HTTPError("http://127.0.0.1:8080/", 400, "Wrong host", {}, None)
        status, result = self.resolve("--client")
        self.assertEqual((status, result["client_url"]), (0, "https://games.example:8444/"))
        self.loopback.assert_not_called()

    def test_gateway_will_not_share_a_redirect_to_localhost(self) -> None:
        for location in (
            "https://localhost./sign-in", "http://127.1/sign-in", "http://[::ffff:127.0.0.1]/sign-in",
            "//[::1]:8080/sign-in", "http://0.0.0.0/sign-in", "//%6cocalhost/sign-in",
            r"\\localhost\sign-in", "https:////localhost/sign-in", "http:localhost/sign-in", "http:/127.1/sign-in",
        ):
            with self.subTest(location=location):
                self.https.return_value = (302, {"location": location})
                status, result = self.resolve("--client")
                self.assertEqual((status, result["issue"]), (1, "forward_redirect_local"))
                self.assertIsNone(result["client_url"])
                self.assertIsNone(result["navigation"])
        self.assertEqual(self.resolve()[0], 0)
        self.assertIsNone(self.resolve()[1]["client_url"])
        for location in ("/sign-in", "https:/localhost", "https://login.example/sign-in"):
            self.https.return_value = (302, {"location": location})
            self.assertEqual(self.resolve("--client")[0], 0)

    def test_missing_route_readiness_command_uses_same_path_without_fragment(self) -> None:
        self.routes.return_value = []
        status, result = self.resolve("--path", "/health?check=1#discard")
        self.assertEqual((status, result["issue"]), (1, "forward_missing"))
        parsed = basaltwater_web._parser().parse_args(result["remediation_argv"][1:])
        self.assertEqual(parsed.health, "/health?check=1")
        self.assertEqual(self.loopback.call_args.args[0].full_url, "http://127.0.0.1:8080/health?check=1")

    def test_duplicate_listeners_require_a_name_or_an_unambiguous_client_route(self) -> None:
        self.routes.return_value = [self.route, {**self.route, "name": "other-route", "listen": 8445}]
        status, result = self.resolve()
        self.assertEqual((status, result["issue"]), (1, "forward_ambiguous"))
        self.assertEqual(result["forwards"], ["game", "other-route"])
        self.https.assert_not_called()
        self.assertEqual(self.resolve("--forward", "other-route")[1]["url"], "https://games.example:8445/")
        self.assertEqual(self.resolve("--forward", "missing")[1]["issue"], "forward_not_matched")
        policy = {**_policy(), "route_access_sources": {"game": []}}
        with patch.object(basaltwater_web, "_load_policy", return_value=policy):
            self.assertEqual(self.resolve("--client")[1]["client_url"], "https://games.example:8445/")
            status, result = self.resolve("--client", "--forward", "game")
            self.assertEqual((status, result["issue"]), (1, "forward_host_only"))
            self.assertIsNone(result["remediation_argv"])
            status, result = self.resolve("--forward", "game")
            self.assertEqual((status, result["url"]), (0, "https://localhost:8444/"))
            self.assertIsNone(result["client_url"])

    def test_missing_route_returns_executable_command(self) -> None:
        self.routes.return_value = []
        status, result = self.resolve()
        self.assertEqual(status, 1)
        self.assertEqual(result["issue"], "forward_missing")
        argv = result["remediation_argv"]
        parsed = basaltwater_web._parser().parse_args(argv[1:])
        self.assertEqual(parsed.to, "127.0.0.1:8080")
        self.assertEqual(parsed.listen, "auto")
        self.assertEqual(parsed.wait, 30)
        self.assertTrue(parsed.json)
        self.https.assert_not_called()

    def test_other_owners_hosts_ports_and_profiles_are_not_reused(self) -> None:
        for changes in (
            {"owner": "other"}, {"target_host": "::1"},
            {"target_port": 8081}, {"profile": "syncthing"},
        ):
            with self.subTest(changes=changes):
                self.routes.return_value = [{**self.route, **changes}]
                _, result = self.resolve()
                self.assertEqual(result["issue"], "forward_missing")
                self.assertIsNone(result["url"])

    def test_suggested_name_does_not_replace_existing_routes(self) -> None:
        self.routes.return_value = [
            {**self.route, "name": "preview-agent-8080", "owner": "other"},
            {**self.route, "name": "preview-agent-8080-2", "target_port": 8081},
        ]
        self.previews.return_value = [{"name": "preview-agent-8080-3"}]
        _, result = self.resolve()
        self.assertEqual(result["remediation_argv"][:4], ["basaltwater-web", "forward", "add", "preview-agent-8080-4"])

    def test_stale_remediation_cannot_replace_or_duplicate_routes(self) -> None:
        self.routes.return_value = []
        _, result = self.resolve("--client")
        command = result["remediation_argv"]
        self.assertIn("--client", command)
        self.assertIn("--create-only", command)
        with (
            patch.object(basaltwater_web.os, "geteuid", return_value=0),
            patch.object(basaltwater_web, "_gateway_lock", side_effect=nullcontext) as lock,
            patch.object(basaltwater_web, "_wait_for_upstream") as wait,
        ):
            for routes, previews in (
                ([{**self.route, "name": command[3], "target_port": 8081}], []),
                ([self.route], []),
                ([], [{"name": command[3]}]),
            ):
                with self.subTest(routes=routes, previews=previews), redirect_stdout(StringIO()) as output:
                    self.routes.return_value = routes
                    self.previews.return_value = previews
                    status = basaltwater_web.main(command[1:])
                    failure = json.loads(output.getvalue())
                    self.assertEqual((status, failure["issue"], failure["effect"]), (1, "forward_conflict", "none"))
        self.assertEqual(lock.call_count, 3)
        wait.assert_not_called()
        self.apply.assert_not_called()

    def test_ipv6_route_and_command_use_bracketed_upstream(self) -> None:
        self.routes.return_value = []
        _, result = self.resolve("--host", "::1", "--profile", "godot")
        self.assertEqual(result["upstream_url"], "http://[::1]:8080/")
        argv = result["remediation_argv"]
        parsed = basaltwater_web._parser().parse_args(argv[1:])
        self.assertEqual(parsed.to, "[::1]:8080")
        self.assertEqual(parsed.profile, "godot")
        self.routes.return_value = [{**self.route, "target_host": "::1"}]
        self.assertEqual(self.resolve("--host", "::1")[0], 0)

    def test_transport_failures_are_classified_by_component(self) -> None:
        for component in ("upstream", "gateway"):
            for error, expected in (
                (ConnectionRefusedError("refused"), "connection_refused"),
                (TimeoutError("timed out"), "timeout"),
                (OSError("no route"), "transport_failure"),
            ):
                with self.subTest(component=component, error=expected):
                    self.routes.return_value = [self.route] if component == "gateway" else []
                    self.loopback.side_effect = None
                    self.https.side_effect = None
                    failure = urllib.error.URLError(error)
                    if component == "gateway":
                        wrapped = RuntimeError("HTTPS request failed")
                        wrapped.__cause__ = failure
                        self.https.side_effect = wrapped
                    else:
                        self.loopback.side_effect = failure
                    status, result = self.resolve()
                    self.assertEqual(status, 1)
                    self.assertEqual(result["component"], component)
                    self.assertEqual(result["issue"], expected)
                    self.assertIsNone(result["navigation"])

    def test_gateway_certificate_failure_is_not_an_application_failure(self) -> None:
        error = RuntimeError("HTTPS request failed")
        error.__cause__ = urllib.error.URLError(ssl.SSLCertVerificationError("untrusted"))
        self.https.side_effect = error
        _, result = self.resolve()
        self.assertEqual(result["component"], "gateway")
        self.assertEqual(result["issue"], "certificate_untrusted")
        self.assertIn("basaltwater-web ca", result["remediation"])

    def test_upstream_http_error_does_not_suggest_exposure(self) -> None:
        self.routes.return_value = []
        self.loopback.side_effect = urllib.error.HTTPError(
            "http://127.0.0.1:8080/", 503, "Unavailable", {}, None,
        )
        _, result = self.resolve()
        self.assertEqual(result["issue"], "http_error")
        self.assertEqual(result["component"], "upstream")
        self.assertEqual(result["upstream_status"], 503)
        self.assertIsNone(result["remediation_argv"])
        self.https.assert_not_called()

    def test_gateway_http_error_retains_url_and_recovery(self) -> None:
        self.https.return_value = (502, {})
        _, result = self.resolve()
        self.assertEqual(result["issue"], "http_error")
        self.assertEqual(result["gateway_status"], 502)
        self.assertIn("basaltwater-web forward doctor game", result["remediation"])
        self.assertEqual(result["url"], "https://games.example:8444/")

    def test_authenticated_forward_can_be_navigated(self) -> None:
        self.https.return_value = (401, {"www-authenticate": 'Basic realm="Preview"'})
        self.assertEqual(self.resolve()[0], 0)
        self.https.return_value = (401, {})
        self.assertEqual(self.resolve()[1]["issue"], "http_error")

    def test_godot_route_requires_isolation_headers(self) -> None:
        self.routes.return_value = [{**self.route, "profile": "godot"}]
        self.assertEqual(self.resolve("--profile", "godot")[1]["issue"], "isolation_headers_missing")
        self.https.return_value = (200, {
            "cross-origin-opener-policy": "same-origin",
            "cross-origin-embedder-policy": "require-corp",
        })
        self.assertEqual(self.resolve("--profile", "godot")[0], 0)

    def test_missing_gateway_has_setup_remediation(self) -> None:
        with patch.object(basaltwater_web, "_load_policy", side_effect=RuntimeError("not configured")):
            _, result = self.resolve()
        self.assertEqual(result["issue"], "gateway_unavailable")
        self.assertIn("saved", result["remediation"])
        self.loopback.assert_not_called()

    def test_invalid_host_or_privileged_port_fails_before_network(self) -> None:
        for extra in (("--host", "192.0.2.1"), ("--host", "localhost"), ("--port", "80"), ("--port", "65536")):
            with self.subTest(extra=extra):
                self.assertEqual(self.resolve(*extra)[0], 2)
        self.loopback.assert_not_called()

    def test_default_output_matches_explicit_json_for_success_and_failure(self) -> None:
        for routes, expected in (([self.route], 0), ([], 1)):
            self.routes.return_value = routes
            output, errors = StringIO(), StringIO()
            with redirect_stdout(output), redirect_stderr(errors):
                self.assertEqual(basaltwater_web.main(["preview", "resolve", "--port", "8080"]), expected)
            self.assertEqual(errors.getvalue(), "")
            result = json.loads(output.getvalue())
            self.assertEqual((expected, result), self.resolve())
            self.assertEqual(result["schema_version"], 1)
            if expected:
                self.assertEqual(result["issue"], "forward_missing")
            else:
                self.assertEqual(result["navigation"], {"url": "https://games.example:8444/"})


class TestInfraWebControl(unittest.TestCase):
    def test_unprivileged_preview_delegates_absolute_project_and_command(self) -> None:
        with (
            patch.object(basaltwater_web.os, "geteuid", return_value=1000),
            patch.object(basaltwater_web_control, "request", return_value=0) as request,
        ):
            result = basaltwater_web.main([
                "preview", "start", "demo", "--project", ".", "--", "./serve", "{port}", "", "--json",
            ])
        self.assertEqual(result, 0)
        delegated = basaltwater_web_control._validate_argv(request.call_args.args[0])
        self.assertEqual(delegated[-7:], ["--project", os.getcwd(), "--", "./serve", "{port}", "", "--json"])
        self.assertEqual(request.call_args.kwargs, {"as_json": False})

    def test_unprivileged_forward_delegates_without_sudo(self) -> None:
        argv = ["forward", "add", "demo", "--to", "127.0.0.1:3000"]
        with (
            patch.object(basaltwater_web.os, "geteuid", return_value=1000),
            patch.object(basaltwater_web_control, "request", return_value=0) as request,
        ):
            self.assertEqual(basaltwater_web.main(argv), 0)
        request.assert_called_once_with(argv, as_json=False)

    def test_unprivileged_forward_link_delegates_absolute_project(self) -> None:
        with (
            patch.object(basaltwater_web.os, "geteuid", return_value=1000),
            patch.object(basaltwater_web_control, "request", return_value=0) as request,
        ):
            self.assertEqual(
                basaltwater_web.main(["forward", "link", "demo", "--project", ".", "--user-unit", "demo.service", "--json"]),
                0,
            )
        delegated = basaltwater_web_control._validate_argv(request.call_args.args[0])
        self.assertEqual(delegated[-2:], ["--project", os.getcwd()])
        self.assertEqual(request.call_args.kwargs, {"as_json": True})

    def test_forward_add_and_link_persist_and_clear_project_and_user_unit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            project = Path(temporary_dir) / "app"
            project.mkdir()
            account = SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid(), pw_name="agent", pw_dir=temporary_dir)
            stored: list[dict[str, object]] = []

            def save_forwards(routes, _policy):
                stored[:] = routes

            def save_state(routes):
                stored[:] = routes

            with (
                patch.object(basaltwater_web.os, "geteuid", return_value=0),
                patch.object(basaltwater_web, "_gateway_lock"),
                patch.object(basaltwater_web, "_load_policy", return_value=_policy()),
                patch.object(basaltwater_web, "_requesting_username", return_value="agent"),
                patch.object(basaltwater_web, "_select_listen_port", return_value=8444),
                patch.object(basaltwater_web, "_load_forwards", side_effect=lambda _p: list(stored)),
                patch.object(basaltwater_web, "_load_previews", return_value=[]),
                patch.object(basaltwater_web, "_apply_forwards", side_effect=save_forwards) as apply_forwards,
                patch.object(basaltwater_web, "_write_forward_state", side_effect=save_state) as write_state,
                patch.object(basaltwater_web.pwd, "getpwnam", return_value=account),
                patch.object(basaltwater_web.pwd, "getpwuid", return_value=account),
                patch.object(basaltwater_web, "_tcp_ready", return_value=True),
            ):
                with redirect_stdout(out := StringIO()):
                    code = basaltwater_web.main([
                        "forward", "add", "app-dev", "--to", "127.0.0.1:3000",
                        "--project", str(project), "--user-unit", "app-dev.service", "--json",
                    ])
                self.assertEqual(code, 0)
                added = json.loads(out.getvalue())
                self.assertEqual(added["project"], str(project.resolve()))
                self.assertEqual(added["user_unit"], "app-dev.service")

                # Re-running forward add preserves recorded project and user_unit.
                with redirect_stdout(StringIO()):
                    self.assertEqual(
                        basaltwater_web.main(["forward", "add", "app-dev", "--to", "127.0.0.1:3001", "--json"]),
                        0,
                    )
                self.assertEqual(stored[0]["project"], str(project.resolve()))
                self.assertEqual(stored[0]["user_unit"], "app-dev.service")

                # forward list exposes safe project_name and unit for the web panel.
                with redirect_stdout(out := StringIO()):
                    self.assertEqual(basaltwater_web.main(["forward", "list", "--json"]), 0)
                listed = json.loads(out.getvalue())["forwards"][0]
                self.assertEqual(listed["project_name"], "app")
                self.assertEqual(listed["unit"], "app-dev.service")

                # forward link updates state without reloading Nginx or UFW.
                apply_forwards.reset_mock()
                with redirect_stdout(out := StringIO()):
                    self.assertEqual(
                        basaltwater_web.main(["forward", "link", "app-dev", "--clear-user-unit", "--json"]),
                        0,
                    )
                apply_forwards.assert_not_called()
                write_state.assert_called_once()
                self.assertNotIn("user_unit", stored[0])
                self.assertEqual(stored[0]["project"], str(project.resolve()))

                # Invalid user unit is rejected cleanly.
                with redirect_stdout(out := StringIO()):
                    self.assertEqual(
                        basaltwater_web.main(["forward", "link", "app-dev", "--user-unit", "../bad.service", "--json"]),
                        2,
                    )
                self.assertEqual(json.loads(out.getvalue())["issue"], "invalid_input")

                # Preflight failures report effect=none and structured issues.
                with redirect_stdout(out := StringIO()):
                    self.assertEqual(
                        basaltwater_web.main(["forward", "link", "missing-route", "--project", str(project), "--json"]),
                        1,
                    )
                missing = json.loads(out.getvalue())
                self.assertEqual(missing["issue"], "forward_not_found")
                self.assertEqual(missing["stage"], "preflight")
                self.assertEqual(missing["effect"], "none")

                with (
                    patch.object(basaltwater_web, "_load_previews", return_value=[{"name": "app-dev", "owner": "agent"}]),
                    redirect_stdout(out := StringIO()),
                ):
                    self.assertEqual(
                        basaltwater_web.main(["forward", "link", "app-dev", "--clear-project", "--json"]),
                        1,
                    )
                managed = json.loads(out.getvalue())
                self.assertEqual(managed["issue"], "preview_managed_route")
                self.assertEqual(managed["stage"], "preflight")
                self.assertEqual(managed["effect"], "none")

    def test_unprivileged_preview_restart_delegates_without_sudo(self) -> None:
        argv = ["preview", "restart", "demo", "--wait", "45", "--json"]
        with (
            patch.object(basaltwater_web.os, "geteuid", return_value=1000),
            patch.object(basaltwater_web_control, "request", return_value=0) as request,
        ):
            self.assertEqual(basaltwater_web.main(argv), 0)
        request.assert_called_once_with(argv, as_json=True)

    def test_control_rejects_commands_outside_owner_scoped_mutations(self) -> None:
        for argv in (["forward", "reconcile"], ["publish", "site"], ["preview", "logs"]):
            with self.subTest(argv=argv), self.assertRaises(ValueError):
                basaltwater_web_control._validate_argv(argv)

    def test_control_reports_whether_a_wait_timeout_preceded_dispatch(self) -> None:
        for sent in (False, True):
            with (
                self.subTest(sent=sent),
                patch.object(basaltwater_web_control.socket, "socket") as socket_factory,
                patch.object(basaltwater_web_control, "_read_message", side_effect=TimeoutError),
                redirect_stdout(output := StringIO()),
            ):
                connection = socket_factory.return_value.__enter__.return_value
                if not sent:
                    connection.connect.side_effect = TimeoutError
                code = basaltwater_web_control.request(["forward", "remove", "demo", "--json"], as_json=True)
            result = json.loads(output.getvalue())
            self.assertEqual((code, result["issue"], result["stage"]), (124, "wait_timeout", "transport"))
            self.assertEqual(result["effect"], "unknown" if sent else "none")

    def test_control_does_not_treat_a_damaged_reply_as_rejected_input(self) -> None:
        with (
            patch.object(basaltwater_web_control.socket, "socket"),
            patch.object(basaltwater_web_control, "_read_message", side_effect=ValueError("malformed reply")),
            redirect_stdout(output := StringIO()),
        ):
            code = basaltwater_web_control.request(["forward", "remove", "demo", "--json"], as_json=True)
        result = json.loads(output.getvalue())
        self.assertEqual((code, result["issue"], result["stage"], result["effect"]),
                         (1, "gateway_receipt_unavailable", "reply", "unknown"))

    def test_control_uses_socket_uid_and_policy_before_execution(self) -> None:
        client, server = socket.socketpair()
        self.addCleanup(client.close)
        self.addCleanup(server.close)
        client.sendall(b'{"argv":["forward","remove","demo"]}\n')
        account = SimpleNamespace(pw_name="agent")
        with (
            patch.object(basaltwater_web_control.pwd, "getpwuid", return_value=account),
            patch.object(basaltwater_web, "_load_policy", return_value=_policy()),
            patch.object(basaltwater_web_control, "_execute", return_value={"status": 0, "stdout": "ok\n", "stderr": ""}) as execute,
        ):
            basaltwater_web_control._handle(server)
        response = json.loads(client.recv(4096))
        self.assertEqual(response["status"], 0)
        execute.assert_called_once_with(["forward", "remove", "demo"], "agent")

    def test_control_denies_uid_missing_from_policy(self) -> None:
        client, server = socket.socketpair()
        self.addCleanup(client.close)
        self.addCleanup(server.close)
        client.sendall(b'{"argv":["forward","remove","demo"]}\n')
        account = SimpleNamespace(pw_name="other")
        with (
            patch.object(basaltwater_web_control.pwd, "getpwuid", return_value=account),
            patch.object(basaltwater_web, "_load_policy", return_value=_policy()),
            patch.object(basaltwater_web_control, "_execute") as execute,
        ):
            basaltwater_web_control._handle(server)
        self.assertEqual(json.loads(client.recv(4096))["status"], 1)
        execute.assert_not_called()

    def test_control_executes_fixed_gateway_with_verified_user_environment(self) -> None:
        with patch.object(basaltwater_web_control.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as run:
            result = basaltwater_web_control._execute(["forward", "remove", "demo"], "agent")
        self.assertEqual(result["status"], 0)
        self.assertEqual(run.call_args.args[0][1], basaltwater_web_control.UTILITY_PATH)
        self.assertEqual(run.call_args.kwargs["env"]["SUDO_USER"], "agent")
        self.assertEqual(run.call_args.kwargs["cwd"], "/")
        self.assertEqual(run.call_args.kwargs["stdin"], basaltwater_web_control.subprocess.DEVNULL)


class TestInfraWebMutationLock(unittest.TestCase):
    def test_invalid_lock_wait_fails_before_opening_lock(self):
        for timeout in (-1, 301, float("nan"), float("inf")):
            with self.subTest(timeout=timeout), patch.object(basaltwater_web.os, "open") as opened:
                with self.assertRaises(ValueError):
                    with basaltwater_web._gateway_lock(timeout):
                        self.fail("Invalid timeout accepted")
                opened.assert_not_called()

    def test_competing_mutations_fail_before_reading_state(self):
        commands = [
            ["forward", "add", "demo", "--to", "127.0.0.1:3000"],
            ["forward", "remove", "demo"], ["forward", "prune", "--yes"],
            ["forward", "reconcile"], ["preview", "start", "demo"],
            ["preview", "stop", "demo"], ["preview", "prune", "--yes"],
            ["preview", "restart", "demo"],
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "mutation.lock")
            real_fstat = os.fstat

            def root_stat(fd):
                info = real_fstat(fd)
                return SimpleNamespace(st_mode=info.st_mode, st_uid=0, st_nlink=info.st_nlink)

            with patch.object(basaltwater_web, "MUTATION_LOCK_FILE", path), patch.object(basaltwater_web.os, "geteuid", return_value=0), patch.object(basaltwater_web.os, "fstat", side_effect=root_stat), patch.object(basaltwater_web, "_load_policy") as load:
                with basaltwater_web._gateway_lock():
                    for command in commands:
                        with self.subTest(command=command), patch("builtins.print"):
                            self.assertEqual(basaltwater_web.main(command), 1)
                    load.assert_not_called()
                # Failure and normal exit both release ownership without unlinking.
                with self.assertRaises(ValueError):
                    with basaltwater_web._gateway_lock():
                        raise ValueError("activation failed")
                with basaltwater_web._gateway_lock():
                    self.assertTrue(os.path.isfile(path))

    def test_rejects_unsafe_lock_without_changing_permissions(self):
        for kind in ("symlink", "hardlink", "fifo", "wrong-owner"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                outside = os.path.join(directory, "outside")
                with open(outside, "w") as file:
                    file.write("preserve")
                os.chmod(outside, 0o644)
                path = os.path.join(directory, "mutation.lock")
                if kind == "symlink":
                    os.symlink(outside, path)
                elif kind == "hardlink":
                    os.link(outside, path)
                elif kind == "fifo":
                    os.mkfifo(path)
                else:
                    with open(path, "w"):
                        pass
                owner_check = patch.object(basaltwater_web.os, "fstat", return_value=SimpleNamespace(st_mode=0o100600, st_uid=12345, st_nlink=1)) if kind == "wrong-owner" else nullcontext()
                with patch.object(basaltwater_web, "MUTATION_LOCK_FILE", path), patch.object(basaltwater_web.os, "geteuid", return_value=0), patch.object(basaltwater_web.os, "fchmod") as chmod, owner_check:
                    with self.assertRaises((OSError, RuntimeError)):
                        with basaltwater_web._gateway_lock():
                            self.fail("Unsafe lock accepted")
                    chmod.assert_not_called()
                self.assertEqual(os.stat(outside).st_mode & 0o777, 0o644)


class TestInfraWebPolicyReconciliation(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        for constant, name in (
            ("POLICY_FILE", "policy.json"),
            ("MUTATION_LOCK_FILE", "mutation.lock"),
            ("FORWARD_STATE_FILE", "forwards.json"),
            ("PREVIEW_STATE_FILE", "previews.json"),
            ("FORWARD_NGINX_SITE", "forwards.conf"),
            ("FORWARD_NGINX_LINK", "enabled.conf"),
        ):
            self.enterContext(patch.object(basaltwater_web, constant, os.path.join(self.directory, name)))
        self.enterContext(patch.object(basaltwater_web.os, "geteuid", return_value=0))
        real_fstat = os.fstat

        def root_stat(descriptor):
            info = real_fstat(descriptor)
            return SimpleNamespace(st_mode=info.st_mode, st_uid=0, st_nlink=info.st_nlink)

        self.enterContext(patch.object(basaltwater_web.os, "fstat", side_effect=root_stat))
        self.run_checked = self.enterContext(patch.object(basaltwater_web, "_run_checked"))
        self.firewall = self.enterContext(patch.object(basaltwater_web, "_reconcile_firewall"))
        self.previous_content = json.dumps(_policy()) + "\n"
        with open(basaltwater_web.POLICY_FILE, "w", encoding="utf-8") as file_obj:
            file_obj.write(self.previous_content)
        self.route = {
            "listen": 8444, "name": "demo", "owner": "agent", "profile": "general",
            "target_host": "127.0.0.1", "target_port": 3000,
        }
        self.write_routes([self.route])
        self.staged = os.path.join(self.directory, "staged.json")
        self.desired = {**_policy(), "access_sources": ["198.51.100.0/24"]}
        with open(self.staged, "w", encoding="utf-8") as file_obj:
            json.dump(self.desired, file_obj)

    def write_routes(self, routes) -> None:
        with open(basaltwater_web.FORWARD_STATE_FILE, "w", encoding="utf-8") as file_obj:
            json.dump({"version": 1, "routes": routes}, file_obj)

    def reconcile(self, *extra: str) -> tuple[int, dict[str, object]]:
        output = StringIO()
        with redirect_stdout(output):
            status = basaltwater_web.main([
                "forward", "reconcile", "--policy", self.staged, "--json", *extra,
            ])
        return status, json.loads(output.getvalue())

    def assert_previous_policy(self) -> None:
        with open(basaltwater_web.POLICY_FILE, encoding="utf-8") as file_obj:
            self.assertEqual(file_obj.read(), self.previous_content)

    def test_staged_policy_preserves_routes_and_reports_unchanged_rerun(self) -> None:
        status, result = self.reconcile()
        self.assertEqual(status, 0)
        self.assertTrue(result["policy_changed"])
        self.assertEqual(basaltwater_web._load_policy(), self.desired)
        self.assertEqual(basaltwater_web._load_forwards(self.desired), [self.route])
        self.firewall.assert_called_once_with([self.route], self.desired)
        self.run_checked.reset_mock()
        status, result = self.reconcile()
        self.assertEqual(status, 0)
        self.assertFalse(result["policy_changed"])
        self.run_checked.assert_not_called()

    def test_setup_replaces_operator_and_sources_without_replaying_bundle_grants(self) -> None:
        with open(basaltwater_web.POLICY_FILE, "w", encoding="utf-8") as file_obj:
            json.dump({**_policy(), "users": ["former", "agent", "publisher"]}, file_obj)

        def stage(**changes):
            with open(self.staged, "w", encoding="utf-8") as file_obj:
                json.dump({**self.desired, **changes}, file_obj)
            self.assertEqual(self.reconcile()[0], 0)
            return basaltwater_web._load_policy()

        current = stage(users=["agent", "new"], registered_publishers=["publisher", "unused"])
        self.assertEqual(current["users"], ["agent", "new", "publisher"])
        self.assertEqual(current["access_sources"], ["198.51.100.0/24"])
        self.assertEqual(set(basaltwater_web._desired_firewall_rules([self.route], current)), {
            "basaltwater HTTPS forward demo 8444/tcp source 198.51.100.0/24",
        })
        self.assertEqual(stage(maintenance=True, users=["former"], access_sources=["192.0.2.0/24"]), current)
        cleared = stage(users=["agent"], access_sources=[])
        self.assertEqual(cleared["users"], ["agent"])
        self.assertEqual(basaltwater_web._desired_firewall_rules([self.route], cleared), {})
        self.assertIn("deny all;", basaltwater_web.render_forward_nginx([self.route], cleared))
        self.assertEqual(stage(maintenance=True), cleared)

    def test_admin_sources_replace_and_clear_independently_of_shared_policy(self) -> None:
        admin = {**self.route, "listen": 8445, "name": "t3code", "target_port": 3773}
        pairing = {**admin, "listen": 8446, "name": "t3code-pairing", "target_port": 3774}
        routes = [self.route, admin, pairing]
        self.write_routes(routes)
        with open(basaltwater_web.POLICY_FILE, "w", encoding="utf-8") as file_obj:
            json.dump({**_policy(), "route_access_sources": {"t3code": ["10.0.0.0/8"]}}, file_obj)
        with open(self.staged, "w", encoding="utf-8") as file_obj:
            json.dump({**self.desired, "route_access_sources": {
                "t3code": ["10.0.1.0/24"], "t3code-pairing": [],
            }}, file_obj)
        self.assertEqual(self.reconcile()[0], 0)
        policy = basaltwater_web._load_policy()
        rules = basaltwater_web._desired_firewall_rules(routes, policy)
        self.assertEqual(set(rules), {
            "basaltwater HTTPS forward demo 8444/tcp source 198.51.100.0/24",
            "basaltwater HTTPS forward t3code 8445/tcp source 10.0.1.0/24",
        })
        rendered = basaltwater_web.render_forward_nginx(routes, policy)
        self.assertIn("allow 10.0.1.0/24;", rendered)
        self.assertNotIn("allow 10.0.0.0/8;", rendered)
        self.assertEqual(rendered.count("deny all;"), 3)
        with open(self.staged, "w", encoding="utf-8") as file_obj:
            json.dump(self.desired, file_obj)
        self.assertEqual(self.reconcile()[0], 0)
        self.assertEqual(basaltwater_web._load_policy(), policy)

    def test_existing_aliases_and_managed_chain_follow_upstream_policy_changes(self) -> None:
        routes = [
            self.route,
            {**self.route, "listen": 8445, "name": "ipv4-alias", "target_host": "127.0.0.2", "target_port": 3773},
            {**self.route, "listen": 8446, "name": "ipv6-alias", "target_host": "::1", "target_port": 3773},
            {**self.route, "listen": 8447, "name": "pairing-alias", "target_host": "::1", "target_port": 3774},
            {**self.route, "listen": 8448, "name": "inner", "target_port": 8447},
            {**self.route, "listen": 8449, "name": "outer", "target_host": "::1", "target_port": 8448},
        ]
        self.write_routes(routes)
        wide = ["192.0.2.0/24", "2001:db8::/32"]
        narrow = ["192.0.2.128/25", "2001:db8:1::/48"]
        outer = ["192.0.2.192/26", "2001:db8::/32"]
        unrelated = ["198.51.100.0/24"]
        for t3_sources, pairing_sources, outer_sources in (
            (wide, wide, outer), (narrow, [], []), (wide, narrow, [outer[0], narrow[1]]),
        ):
            with self.subTest(t3=t3_sources, pairing=pairing_sources):
                with open(self.staged, "w", encoding="utf-8") as file_obj:
                    json.dump({
                        **self.desired,
                        "access_sources": [],
                        "route_access_sources": {"outer": outer, "demo": unrelated},
                        "upstream_access_sources": {"3773": t3_sources, "3774": pairing_sources},
                    }, file_obj)
                self.assertEqual(self.reconcile()[0], 0)
                policy = basaltwater_web._load_policy()
                with open(basaltwater_web.FORWARD_NGINX_SITE, encoding="utf-8") as file_obj:
                    blocks = file_obj.read().split("\nserver {")[1:]
                expected = (unrelated, t3_sources, t3_sources, pairing_sources, pairing_sources, outer_sources)
                for route, block, allowed in zip(routes, blocks, expected, strict=True):
                    listen = route["listen"]
                    self.assertIn(f"listen {listen} ssl;", block)
                    self.assertIn(f"listen [::]:{listen} ssl;", block)
                    self.assertIn("set_real_ip_from unix:;", block)
                    self.assertIn("deny all;", block)
                    self.assertEqual(
                        [line.strip() for line in block.splitlines() if line.strip().startswith("allow ")],
                        ["allow 127.0.0.0/8;", "allow ::1;", *[f"allow {source};" for source in allowed]],
                    )
                self.assertEqual(set(basaltwater_web._desired_firewall_rules(routes, policy)), {
                    f"basaltwater HTTPS forward {route['name']} {route['listen']}/tcp source {source}"
                    for route, allowed in zip(routes, expected, strict=True) for source in allowed
                })

        # An unrelated setup stages no port restrictions. Existing ones are retained.
        with open(self.staged, "w", encoding="utf-8") as file_obj:
            json.dump({**self.desired, "access_sources": []}, file_obj)
        self.assertEqual(self.reconcile()[0], 0)
        self.assertEqual(basaltwater_web._load_policy(), policy)
        with redirect_stdout(StringIO()):
            self.assertEqual(basaltwater_web.main(["forward", "reconcile", "--json"]), 0)
        self.assertEqual(self.firewall.call_args.args, (routes, policy))

    def test_new_alias_is_restricted_without_the_canonical_route(self) -> None:
        with open(self.staged, "w", encoding="utf-8") as file_obj:
            json.dump({
                **self.desired,
                "access_sources": [],
                "upstream_access_sources": {"3773": []},
            }, file_obj)
        self.assertEqual(self.reconcile()[0], 0)
        output = StringIO()
        with (
            patch.object(basaltwater_web, "_port_available", return_value=True),
            patch.object(basaltwater_web, "_requesting_username", return_value="agent"),
            redirect_stdout(output),
        ):
            self.assertEqual(basaltwater_web.main([
                "forward", "add", "alias", "--to", "[::1]:3773", "--json",
            ]), 0)
        self.assertEqual(json.loads(output.getvalue())["url"], "https://localhost:8445/")
        routes, policy = self.firewall.call_args.args
        self.assertEqual(basaltwater_web._desired_firewall_rules(routes, policy), {})
        with open(basaltwater_web.FORWARD_NGINX_SITE, encoding="utf-8") as file_obj:
            content = file_obj.read()
        self.assertEqual(content.count("deny all;"), 2)
        self.assertIn("proxy_pass http://[::1]:3773;", content)

    def test_wait_reads_routes_only_after_competing_mutation_finishes(self) -> None:
        other_route = {**self.route, "listen": 8445, "name": "other", "target_port": 3001}
        with open(basaltwater_web.MUTATION_LOCK_FILE, "w") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)

            def finish_mutation(_seconds):
                self.write_routes([self.route, other_route])
                fcntl.flock(holder, fcntl.LOCK_UN)

            with patch.object(basaltwater_web.time, "sleep", side_effect=finish_mutation) as sleep:
                status, result = self.reconcile("--lock-timeout", "300")
        self.assertEqual(status, 0)
        self.assertEqual(result["forwards"], 2)
        sleep.assert_called_once()
        self.assertEqual(basaltwater_web._load_forwards(self.desired), [self.route, other_route])

    def test_wait_timeout_leaves_policy_and_routes_untouched(self) -> None:
        with basaltwater_web._gateway_lock():
            with (
                patch.object(basaltwater_web.time, "monotonic", side_effect=[0, 301]),
                patch.object(basaltwater_web.time, "sleep") as sleep,
                patch.object(basaltwater_web, "_read_json") as read,
            ):
                status, result = self.reconcile("--lock-timeout", "300")
        self.assertEqual(status, 1)
        self.assertIn("waiting 300s", result["error"])
        read.assert_not_called()
        sleep.assert_not_called()
        self.run_checked.assert_not_called()
        self.assert_previous_policy()
        self.assertEqual(basaltwater_web._load_forwards(_policy()), [self.route])

    def test_activation_failure_restores_policy_site_routes_and_old_firewall_sources(self) -> None:
        previous_site = basaltwater_web.render_forward_nginx([self.route], _policy())
        with open(basaltwater_web.FORWARD_NGINX_SITE, "w", encoding="utf-8") as file_obj:
            file_obj.write(previous_site)

        def fail_activation(command, _label):
            if command == ["systemctl", "reload", "nginx"] and self.run_checked.call_count == 2:
                raise RuntimeError("reload failed")

        self.run_checked.side_effect = fail_activation
        status, result = self.reconcile()
        self.assertEqual(status, 1)
        self.assertIn("reload failed", result["error"])
        self.assert_previous_policy()
        self.assertEqual(basaltwater_web._load_forwards(_policy()), [self.route])
        with open(basaltwater_web.FORWARD_NGINX_SITE, encoding="utf-8") as file_obj:
            self.assertEqual(file_obj.read(), previous_site)
        self.assertFalse(os.path.lexists(basaltwater_web.FORWARD_NGINX_LINK))
        self.assertEqual(self.firewall.call_args_list[-1].args, ([self.route], _policy()))
        with basaltwater_web._gateway_lock():
            pass

    def test_failed_first_policy_does_not_leave_new_managed_state(self) -> None:
        os.unlink(basaltwater_web.POLICY_FILE)
        os.unlink(basaltwater_web.FORWARD_STATE_FILE)
        self.run_checked.side_effect = RuntimeError("nginx validation failed")
        self.assertEqual(self.reconcile()[0], 1)
        for path in (
            basaltwater_web.POLICY_FILE, basaltwater_web.FORWARD_STATE_FILE,
            basaltwater_web.FORWARD_NGINX_SITE, basaltwater_web.FORWARD_NGINX_LINK,
        ):
            self.assertFalse(os.path.lexists(path))

    def test_rollback_failure_is_reported_while_previous_policy_is_restored(self) -> None:
        self.run_checked.side_effect = RuntimeError("nginx unavailable")
        status, result = self.reconcile()
        self.assertEqual(status, 1)
        self.assertIn("HTTPS forwarding rollback failed", result["error"])
        self.assert_previous_policy()

    def test_invalid_staged_policy_or_orphaned_owner_fails_before_mutation(self) -> None:
        for desired in ({**self.desired, "users": ["other"]}, {**self.desired, "version": 2}):
            with self.subTest(desired=desired):
                with open(self.staged, "w", encoding="utf-8") as file_obj:
                    json.dump(desired, file_obj)
                self.assertEqual(self.reconcile()[0], 1)
                self.assert_previous_policy()
                self.run_checked.assert_not_called()

    def test_staged_policy_cannot_be_applied_by_unprivileged_caller(self) -> None:
        with patch.object(basaltwater_web.os, "geteuid", return_value=1000):
            status, result = self.reconcile()
        self.assertEqual(status, 1)
        self.assertIn("control service", result["error"])
        self.assert_previous_policy()
        self.run_checked.assert_not_called()


class TestInfraWebGames(unittest.TestCase):
    def test_doctor_rejects_missing_godot_serving_requirements(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            site = os.path.join(directory, "agent", "demo")
            os.makedirs(site)
            metadata = os.path.join(site, basaltwater_web.static_web_publish.METADATA_FILE)
            with open(metadata, "w", encoding="utf-8") as file_obj:
                json.dump({"profile": "godot"}, file_obj)
            base = "https://games.example:8443/sites/agent/demo/"
            account = SimpleNamespace(pw_uid=os.getuid(), pw_name="agent")
            isolated = {
                "cross-origin-opener-policy": "same-origin",
                "cross-origin-embedder-policy": "require-corp",
            }
            for html_headers, wasm_response, expected_error in (
                ({}, (206, {"content-type": "application/wasm"}), "missing Cross-Origin-Opener-Policy"),
                (isolated, (404, {}), "WASM endpoint returned 404"),
            ):
                with (
                    self.subTest(expected_error=expected_error),
                    patch.object(basaltwater_web.static_web_publish, "SITES_ROOT", directory),
                    patch.object(basaltwater_web, "_site_account", return_value=account),
                    patch.object(basaltwater_web.static_web_publish, "published_url", return_value=base),
                    patch.object(basaltwater_web, "_https_headers",
                                 side_effect=[(200, html_headers), wasm_response]) as request,
                    redirect_stdout(StringIO()) as stdout,
                ):
                    status = basaltwater_web.main(["site", "doctor", "demo", "--json"])
                    self.assertEqual(status, 1)
                    self.assertIn(expected_error, " ".join(json.loads(stdout.getvalue())["errors"]))
                    self.assertEqual(request.call_args.args, (base + "index.wasm",))

    def test_remove_deletes_only_confirmed_owned_game(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            games_root = os.path.join(temporary_dir, "games")
            user_root = os.path.join(games_root, "agent")
            game_root = os.path.join(user_root, "demo")
            os.makedirs(game_root)
            basaltwater_web.static_web_publish._write_godot_profile(game_root)
            with open(os.path.join(game_root, "index.html"), "w", encoding="utf-8"):
                pass
            account = SimpleNamespace(pw_uid=os.getuid(), pw_name="agent")
            with (
                patch.object(basaltwater_web.static_web_publish, "SITES_ROOT", games_root),
                patch.object(basaltwater_web, "_site_account", return_value=account),
                patch.object(
                    basaltwater_web.static_web_publish,
                    "BASE_URL_FILE",
                    os.path.join(temporary_dir, "base-url"),
                ),
            ):
                result = basaltwater_web.main(["remove", "demo", "--yes"])

            self.assertEqual(result, 0)
            self.assertFalse(os.path.exists(game_root))
            self.assertTrue(os.path.isfile(os.path.join(user_root, "index.html")))

    def test_doctor_requires_godot_headers_and_wasm_mime(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            games_root = os.path.join(temporary_dir, "games")
            game_root = os.path.join(games_root, "agent", "demo")
            os.makedirs(game_root)
            basaltwater_web.static_web_publish._write_godot_profile(game_root)
            with open(os.path.join(game_root, "index.html"), "w", encoding="utf-8"):
                pass
            with open(os.path.join(game_root, "demo.wasm"), "w", encoding="utf-8"):
                pass
            with open(os.path.join(game_root, ".hidden.wasm"), "w", encoding="utf-8"):
                pass
            account = SimpleNamespace(pw_uid=os.getuid(), pw_name="agent")
            response_headers = [
                (
                    200,
                    {
                        "cross-origin-opener-policy": "same-origin",
                        "cross-origin-embedder-policy": "require-corp",
                    },
                ),
                (206, {"content-type": "application/wasm"}),
            ]
            with (
                patch.object(basaltwater_web.static_web_publish, "SITES_ROOT", games_root),
                patch.object(basaltwater_web, "_site_account", return_value=account),
                patch.object(
                    basaltwater_web.static_web_publish,
                    "BASE_URL_FILE",
                    os.path.join(temporary_dir, "base-url"),
                ),
                patch.object(
                    basaltwater_web.static_web_publish,
                    "published_url",
                    return_value="https://games.example:8443/sites/agent/demo/",
                ),
                patch.object(basaltwater_web, "_https_headers", side_effect=response_headers * 2) as fetch,
            ):
                self.assertEqual(basaltwater_web.main(["site", "doctor", "demo", "--json"]), 0)
                self.assertEqual(fetch.call_args.args[0], "https://games.example:8443/sites/agent/demo/demo.wasm")
                with open(os.path.join(game_root, "index.wasm"), "w", encoding="utf-8"):
                    pass
                self.assertEqual(basaltwater_web.main(["site", "doctor", "demo", "--json"]), 0)
                self.assertEqual(fetch.call_args.args[0], "https://games.example:8443/sites/agent/demo/index.wasm")


if __name__ == "__main__":
    unittest.main()
