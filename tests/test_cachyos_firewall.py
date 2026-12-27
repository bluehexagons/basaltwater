"""Workstation firewall behavior, with all system operations mocked."""

from __future__ import annotations

from contextlib import ExitStack
import json
from pathlib import Path
from subprocess import CompletedProcess
import tempfile
import unittest
from unittest.mock import patch

import basaltwater
from common import cachyos_firewall as firewall
from lib.cachyos import cachyos_config_from_args


class FirewallTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.parser, _, _ = basaltwater.create_basaltwater_parser()

    def test_privileged_capture_retains_authenticated_terminal_and_reports_errors(self):
        command = ["sudo", "-n", "ufw", "status", "numbered"]

        def stream(argv, **kwargs):
            self.assertEqual(argv, command)
            self.assertTrue(kwargs["interactive"])
            self.assertEqual(kwargs["timeout"], 60)
            kwargs["on_output"]("Status: active\n")
            return 0

        with patch.object(firewall, "run_streamed", side_effect=stream):
            self.assertEqual(firewall._sudo_capture(command).stdout, "Status: active\n")
        with patch.object(firewall, "run_streamed", return_value=1), \
                self.assertRaises(firewall.CommandExecutionError):
            firewall._sudo_capture(command)

    def config(self, *options):
        return cachyos_config_from_args(self.parser.parse_args([
            "setup", "agent_cachyos", "localhost", "human", "--agent-tool", "codex", *options,
        ]))

    def test_explicit_sources_roundtrip_and_no_lan_is_supported(self):
        config = self.config("--access-source", "192.168.3.4", "10.1.2.0/24")
        with patch.object(firewall, "run") as command:
            self.assertEqual(firewall.access_sources(config), ["10.1.2.0/24", "192.168.3.4/32"])
        command.assert_not_called()
        self.assertTrue(firewall.firewall_requested(self.config("--no-lan-access")))
        self.assertFalse(firewall.firewall_requested(self.config()))
        for value in ("0.0.0.0/0", "192.0.2.0/24", "::/0", "fd00::/64", "192.168.0.0/8"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.config("--access-source", value)

    def test_discovery_uses_real_default_interface_prefix_and_rejects_ambiguity(self):
        routes = [{"dev": "eth0", "gateway": "10.2.3.1"}]
        addresses = [{"ifname": "eth0", "link_type": "ether", "addr_info": [
            {"local": "10.2.3.4", "prefixlen": 23, "scope": "global"},
        ]}, {"ifname": "docker0", "addr_info": [
            {"local": "172.17.0.1", "prefixlen": 16, "scope": "global"},
        ]}]
        def run(command, **kwargs):
            return CompletedProcess(command, 0, json.dumps(routes if "route" in command else addresses))
        with patch.object(firewall, "run", side_effect=run):
            self.assertEqual(firewall.access_sources(self.config("--lan-access")), ["10.2.2.0/23"])
            routes.append({"dev": "tun0", "gateway": "10.5.0.1"})
            with self.assertRaisesRegex(ValueError, "--access-source"):
                firewall.access_sources(self.config("--lan-access"))

    def test_lan_and_explicit_sources_are_combined_without_bypassing_discovery(self):
        routes = [{"dev": "eth0", "gateway": "192.168.0.1"}]
        addresses = [{"ifname": "eth0", "link_type": "ether", "addr_info": [
            {"local": "192.168.0.158", "prefixlen": 24, "scope": "global"},
        ]}]

        def run(command, **kwargs):
            return CompletedProcess(command, 0, json.dumps(routes if "route" in command else addresses))

        with patch.object(firewall, "run", side_effect=run):
            for explicit in (("192.168.68.0/22",), ("192.168.68.0/22", "192.168.0.0/24")):
                with self.subTest(explicit=explicit):
                    config = self.config("--lan-access", "--access-source", *explicit)
                    self.assertEqual(firewall.access_sources(config), ["192.168.0.0/24", "192.168.68.0/22"])
            routes.append({"dev": "wlan0", "gateway": "10.2.3.1"})
            with self.assertRaisesRegex(ValueError, "--no-lan-access --access-source"):
                firewall.access_sources(config)

    def test_custom_t3_port_cannot_reopen_protected_services(self):
        for port in (3389, 47984, 47989, 47990, 48010):
            with self.subTest(port=port), self.assertRaisesRegex(ValueError, "protected RDP/Sunshine"):
                self.config("--web-interface", "t3code", "--web-interface-port", str(port), "--lan-access")

    def test_access_flags_do_not_widen_default_web_bind(self):
        for options in (("--lan-access",), ("--access-source", "10.2.3.4")):
            with self.subTest(options=options):
                self.assertEqual(self.config("--web-interface", "t3code", *options).web_interface_host,
                                 "127.0.0.1")

    def test_conflicting_manager_and_ipv6_disabled_stop_preflight(self):
        with patch.object(firewall, "can_manage_firewall", return_value=True), \
                patch.object(firewall, "run", return_value=CompletedProcess([], 0, "active\n")):
            with self.assertRaisesRegex(ValueError, "firewalld"):
                firewall.preflight_firewall(self.config("--no-lan-access"))
        with patch.object(firewall, "can_manage_firewall", return_value=True), \
                patch.object(firewall, "run", return_value=CompletedProcess([], 3, "inactive\n")), \
                patch.object(Path, "exists", return_value=True), \
                patch.object(Path, "read_text", return_value="IPV6=no\n"):
            with self.assertRaisesRegex(ValueError, "IPV6=yes"):
                firewall.preflight_firewall(self.config("--no-lan-access"))

    def test_preview_never_runs_commands_or_creates_state(self):
        config = self.config("--lan-access", "--dry-run")
        with patch.object(firewall, "run") as command, patch.object(firewall.os, "open") as opened:
            firewall.configure_firewall(config)
        command.assert_not_called()
        opened.assert_not_called()

    def test_ufw_uses_the_workstation_package_step_and_respects_upgrade_deferral(self):
        from common import cachyos_steps as steps
        from lib.package_update_errors import classify_pacman_failure, record_deferred_update

        config = self.config("--lan-access")
        record_deferred_update(config, scope="system_packages", step="upgrade",
                               failure=classify_pacman_failure("unable to lock database", 1))
        with patch.object(steps, "_home", return_value=Path("/home/human")), \
                patch.object(steps.shutil, "which", return_value=None), \
                patch.object(steps, "is_dry_run", return_value=False), patch.object(steps, "run") as run:
            baseline = steps.cachyos_packages(self.config())
            self.assertNotIn("ufw", baseline)
            self.assertIn("ufw", steps.cachyos_packages(self.config("--no-lan-access")))
            run.return_value = CompletedProcess([], 0, "\n".join(baseline), "")
            with self.assertRaisesRegex(RuntimeError, "partial upgrade.*ufw"):
                steps.install_cachyos_packages(config)
            self.assertEqual([call.args[0] for call in run.call_args_list], [["pacman", "-Qq"]])

    def test_ssh_plan_restricts_sources_before_starting_daemon(self):
        from common.cachyos_ssh import configure
        from common.cachyos_steps import reconcile_cachyos_user_cache, save_cachyos_setup
        from plugins.cachyos import build_cachyos_steps

        config = self.config("--ssh", "--ssh-password-window", "15", "--access-source", "10.3.0.0/24")
        functions = [function for _, function in build_cachyos_steps(config)]
        self.assertLess(functions.index(firewall.configure_firewall), functions.index(configure))
        self.assertLess(functions.index(reconcile_cachyos_user_cache), functions.index(configure))
        self.assertLess(functions.index(configure), functions.index(save_cachyos_setup))
        self.assertNotIn(configure, [function for _, function in build_cachyos_steps(self.config())])

    def test_broad_rules_restricted_rerun_and_deselection_close_access(self):
        # Model UFW's equivalence behavior: prepend skips matching tuples even
        # if the action/comment differs; non-positional commands replace them.
        rules = []
        calls = []
        for ipv6 in (False, True):
            for protocol, port in firewall.GUARDED:
                rules.append([protocol, port, "Anywhere", ipv6, "allow", "legacy"])

        def render():
            lines = ["Status: active"]
            for index, (proto, port, source, ipv6, action, comment) in enumerate(rules, 1):
                suffix = " (v6)" if ipv6 else ""
                lines.append(f"[{index:2}] {port}/{proto}{suffix}  {action.upper()} IN  {source}{suffix} # {comment}")
            return "\n".join(lines)

        def run(command, **kwargs):
            calls.append(command)
            if command[0] == "ip":
                data = ([{"dev": "eth0", "gateway": "192.168.0.1"}] if "route" in command else [
                    {"ifname": "eth0", "link_type": "ether", "addr_info": [
                        {"local": "192.168.0.158", "prefixlen": 24, "scope": "global"},
                    ]},
                ])
                return CompletedProcess(command, 0, json.dumps(data))
            if len(command) > 2 and command[2] in {"iptables-save", "ip6tables-save"}:
                lines = [":INPUT DROP [0:0]"]
                for protocol, port, source, ipv6, action, _ in rules:
                    if ipv6 != (command[2] == "ip6tables-save"):
                        continue
                    restriction = f" -s {source}" if source != "Anywhere" else ""
                    verdict = "ACCEPT" if action == "allow" else "DROP"
                    lines.append(f"-A INPUT{restriction} -p {protocol} --dport {port} -j {verdict}")
                return CompletedProcess(command, 0, "\n".join(lines))
            if "ufw" not in command:
                return CompletedProcess(command, 0, "")
            args = command[command.index("ufw") + 1:]
            if args == ["status", "numbered"]:
                return CompletedProcess(command, 0, render())
            if args[:2] == ["--force", "delete"]:
                if len(args) == 3:
                    rules.pop(int(args[2]) - 1)
                    return CompletedProcess(command, 0, "deleted")
                self.fail("Unexpected exact-rule adoption in fixture")
            if args[0] == "default" or args == ["--force", "enable"]:
                return CompletedProcess(command, 0, "")
            prepend = args[0] == "prepend"
            if prepend:
                args = args[1:]
            action = args[0]
            proto, port = args[args.index("proto") + 1], args[args.index("port") + 1]
            source = args[args.index("from") + 1]
            source = "Anywhere" if source == "any" else source
            comment = args[args.index("comment") + 1]
            skipped = False
            for ipv6 in ((False, True) if source == "Anywhere" else (False,)):
                key = [proto, port, source, ipv6]
                existing = next((i for i, rule in enumerate(rules) if rule[:4] == key), None)
                if existing is not None and prepend:
                    skipped = True
                elif existing is not None:
                    rules[existing] = [*key, action, comment]
                else:
                    rules.insert(0 if prepend else len(rules), [*key, action, comment])
            return CompletedProcess(command, 0, "Skipping inserting existing rule" if skipped else "added")

        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            stack.enter_context(patch("common.cachyos_steps._home", return_value=Path(directory)))
            stack.enter_context(patch.object(firewall, "preflight_firewall"))
            stack.enter_context(patch.object(firewall, "is_dry_run", return_value=False))
            stack.enter_context(patch.object(firewall, "run", side_effect=run))
            def stream(command, **kwargs):
                result = run(command)
                kwargs["on_output"](result.stdout)
                return result.returncode
            stack.enter_context(patch.object(firewall, "run_streamed", side_effect=stream))
            guards = len(firewall.GUARDED)
            for options, sources, ssh_ports in (
                (("--access-source", "192.168.1.0/24"), {"192.168.1.0/24"}, set()),
                (("--lan-access", "--access-source", "192.168.68.0/22"), {"192.168.0.0/24", "192.168.68.0/22"}, set()),
                (("--no-lan-access", "--access-source", "10.3.0.0/24"), {"10.3.0.0/24"}, set()),
                (("--ssh", "--ssh-password-window", "15", "--access-source", "10.3.0.0/24"),
                 {"10.3.0.0/24"}, {"22", "2222"}),
                (("--ssh", "--access-source", "10.3.0.0/24"), {"10.3.0.0/24"}, {"22"}),
                (("--no-ssh", "--access-source", "10.3.0.0/24"), {"10.3.0.0/24"}, set()),
            ):
                config = self.config("--t3code-desktop", "--sunshine", *options)
                firewall.configure_firewall(config)
                allows = [rule for rule in rules if rule[4] == "allow"]
                self.assertEqual({rule[2] for rule in allows}, sources)
                self.assertTrue(all(not rule[3] for rule in allows))
                self.assertNotIn("47990", [rule[1] for rule in allows])
                self.assertNotIn("3389", [rule[1] for rule in allows])
                self.assertEqual({rule[1] for rule in allows} & {"22", "2222"}, ssh_ports)
                if "2222" in ssh_ports:
                    guards = len(firewall.GUARDED) + 2
                self.assertEqual(len(allows), (5 + len(ssh_ports)) * len(sources))
                self.assertEqual(len(rules), guards * 2 + len(allows))
            firewall.configure_firewall(self.config("--no-lan-access"))
            self.assertFalse(any(rule[4] == "allow" for rule in rules))
        self.assertFalse(any("reset" in call for call in calls))
        self.assertIn(["sudo", "-n", "systemctl", "enable", "--now", "ufw.service"], calls)

    def test_earlier_unmanaged_allow_cannot_be_reported_as_protected(self):
        status = "\n".join([
            "Status: active", "[ 1] Anywhere ALLOW IN Anywhere",
            "[ 2] 3773/tcp DENY IN Anywhere # basaltwater-cachyos:guard",
            "[ 3] 3773/tcp (v6) DENY IN Anywhere (v6) # basaltwater-cachyos:guard",
        ])
        with self.assertRaisesRegex(RuntimeError, "earlier unmanaged"):
            firewall.verify_rule_order(status, {("tcp", "3773")})

    def test_command_failure_never_opens_new_sources(self):
        with patch.object(firewall, "preflight_firewall"), \
                patch.object(firewall, "run", return_value=CompletedProcess([], 0, "")) as run, \
                patch.object(firewall, "run_streamed", side_effect=RuntimeError("fixture")) as stream:
            with self.assertRaises(RuntimeError):
                firewall._configure_firewall(self.config("--t3code-desktop", "--access-source", "10.1.2.3"))
            self.assertFalse(any("allow" in call.args[0] for call in run.call_args_list))
            self.assertFalse(any("allow" in call.args[0] for call in stream.call_args_list))


if __name__ == "__main__":
    unittest.main()
