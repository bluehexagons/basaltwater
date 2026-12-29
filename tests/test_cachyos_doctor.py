"""Portable qualification contract tests; no live desktop or system mutations."""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import basaltwater
from lib import cachyos_doctor as doctor
from lib.cachyos_input import collect_input_environment
from lib.local_cli import run_local_command

DPMS_PROBE = ["/usr/bin/env", "WAYLAND_DISPLAY=wayland-0", "QT_QPA_PLATFORM=wayland",
              "/usr/bin/kscreen-doctor", "--dpms", "show"]


class CapabilityContractTests(unittest.TestCase):
    def setUp(self):
        self.record = doctor.CapabilityResult(
            "desktop.portal", "deferred", "Qualification pending.", "alice", "wayland",
            "2026-09-14T12:00:00+00:00", origin="portal",
        )

    def test_complete_json_roundtrip_preserves_unknowns(self):
        restored = doctor.CapabilityResult.from_dict(json.loads(json.dumps(self.record.to_dict())))
        self.assertEqual(restored, self.record)
        self.assertIsNone(restored.selected)
        self.assertIsNone(restored.interactive_required)
        self.assertIsNone(restored.last_verified)

    def test_invalid_contract_values_fail_closed(self):
        for values in (
            {"schema_version": 2}, {"schema_version": True}, {"selected": 1},
            {"interactive_required": "yes"}, {"name": "../portal"},
            {"owner": "alice\n"}, {"session": "remote"}, {"state": "ready"},
            {"origin": "arbitrary"}, {"sensitivity": "screenshot"},
            {"reason": "secret\nvalue"}, {"reason": "x" * 513},
            {"version": "secret\nvalue"}, {"version": "1" * 129},
            {"observed_at": None}, {"observed_at": "2026-09-14"},
            {"last_verified": "yesterday"},
        ):
            with self.subTest(values=values), self.assertRaises(ValueError):
                replace(self.record, **values)

    def test_partial_or_extended_records_are_rejected(self):
        for value in ({}, {**self.record.to_dict(), "credentials": "secret"}):
            with self.assertRaises(ValueError):
                doctor.CapabilityResult.from_dict(value)


class ProbeTests(unittest.TestCase):
    def test_bounded_runner_uses_sanitized_local_environment(self):
        def stream(command, **kwargs):
            self.assertEqual(command, ["/usr/bin/pacman", "-Q", "--", "kwin"])
            self.assertEqual(kwargs["timeout"], doctor.PROBE_TIMEOUT)
            self.assertEqual(kwargs["cwd"], "/")
            self.assertEqual(kwargs["env"]["DBUS_SESSION_BUS_ADDRESS"], "unix:path=/run/user/1000/bus")
            self.assertEqual(kwargs["env"]["COREPACK_ENABLE_NETWORK"], "0")
            self.assertEqual(kwargs["env"]["COREPACK_ENABLE_PROJECT_SPEC"], "0")
            for key in ("TOKEN", "LD_PRELOAD", "HTTP_PROXY", "HOME"):
                self.assertNotIn(key, kwargs["env"])
            kwargs["on_output"]("kwin 6.0.0-1\n")
            return 0

        with patch.dict("os.environ", {"TOKEN": "secret", "DBUS_SESSION_BUS_ADDRESS": "tcp:host=remote"}), \
                patch.object(doctor, "run_streamed", side_effect=stream):
            self.assertEqual(doctor._probe(["/usr/bin/pacman", "-Q", "--", "kwin"], 1000),
                             ("ok", "kwin 6.0.0-1\n"))

    def test_output_overflow_aborts_stream_and_discards_output(self):
        def stream(_command, **kwargs):
            kwargs["on_output"]("private data\n")
            kwargs["on_output"]("x" * doctor.OUTPUT_LIMIT)
            self.fail("Output callback must abort the bounded runner")

        with patch.object(doctor, "run_streamed", side_effect=stream):
            self.assertEqual(doctor._probe(["/usr/bin/pacman"], 1000), ("output-limit", ""))

    def test_empty_upgrade_query_is_success_but_other_exit_one_results_fail(self):
        with patch.object(doctor, "run_streamed", return_value=1):
            self.assertEqual(doctor._probe(["/usr/bin/pacman", "-Qu"], 1000), ("ok", ""))
            self.assertEqual(doctor._probe(["/usr/bin/pacman", "-Q", "--", "missing"], 1000), ("error", ""))

        def stream(_command, **kwargs):
            kwargs["on_output"]("error: private database path\n")
            return 1

        with patch.object(doctor, "run_streamed", side_effect=stream):
            self.assertEqual(doctor._probe(["/usr/bin/pacman", "-Qu"], 1000), ("error", ""))

    def test_errors_never_publish_raw_output(self):
        for error, expected in ((FileNotFoundError("secret"), "missing"),
                                (TimeoutError("secret"), "error"),
                                (PermissionError("secret"), "error")):
            with self.subTest(error=error), patch.object(doctor, "run_streamed", side_effect=error):
                self.assertEqual(doctor._probe(["/usr/bin/pacman"], 1000), (expected, ""))

        def stream(_command, **kwargs):
            kwargs["on_output"]("secret")
            return 1

        with patch.object(doctor, "run_streamed", side_effect=stream):
            self.assertEqual(doctor._probe(["/usr/bin/pacman"], 1000), ("error", ""))

    def test_local_pacman_query_ignores_known_sync_db_signature_stderr_only(self):
        sync_err = 'error: cachyos-extra-v3: signature from "CachyOS <admin@cachyos.org>" is invalid\n'

        def stream_sync_noise(command, **kwargs):
            self.assertIn("on_error", kwargs)
            kwargs["on_error"](sync_err)
            kwargs["on_output"]("kwin 6.0.0-1\n")
            return 0

        with patch.object(doctor, "run_streamed", side_effect=stream_sync_noise):
            self.assertEqual(doctor._probe(["/usr/bin/pacman", "-Q", "--", "kwin"], 1000),
                             ("ok", "kwin 6.0.0-1\n"))

        def stream_unexpected_error(command, **kwargs):
            kwargs["on_error"]("error: could not open local database\n")
            kwargs["on_output"]("kwin 6.0.0-1\n")
            return 0

        with patch.object(doctor, "run_streamed", side_effect=stream_unexpected_error):
            self.assertEqual(doctor._probe(["/usr/bin/pacman", "-Q", "--", "kwin"], 1000),
                             ("error", ""))

    def test_mixed_package_query_credits_only_named_installed_providers(self):
        packages = ("material-maker-bin", "material-maker", "firefox", "kwin", "example-tool")

        def stream(command, **kwargs):
            self.assertEqual(command, ["/usr/bin/pacman", "-Q", "--", *packages])
            kwargs["on_output"]("material-maker-bin 1.8-1\nmaterial-maker-bin 1.8-1\n")
            kwargs["on_error"]('error: example-repo: signature from "Example" is invalid\n')
            kwargs["on_error"]("error: package 'firefox' was not found\n")
            kwargs["on_output"]("kwin 6.8.4-1.1\nother-provider 1.0-1\n")
            return 1

        with patch.object(doctor, "run_streamed", side_effect=stream) as probe:
            self.assertEqual(doctor._package_versions(packages, 1000), {
                "material-maker-bin": "1.8-1", "kwin": "6.8.4-1.1",
            })
        probe.assert_called_once()

    def test_inconsistent_package_queries_do_not_supply_versions(self):
        missing = "error: package 'firefox' was not found\n"
        for code, output, errors in (
            (1, "kwin 6.8-1\n", ""),
            (1, "kwin 6.8-1\n", "error: package 'kwin' was not found\n"),
            (1, "kwin 6.8-1\n", "error: package 'other' was not found\n"),
            (1, "kwin 6.8-1\n", missing + "error: private local database failure\n"),
            (2, "kwin 6.8-1\n", missing),
            (0, "kwin 6.8-1\n", ""),
            (0, "kwin 6.8-1\nkwin 6.7-1\n", ""),
            (0, "kwin 6.8-1\nfirefox invalid output\n", ""),
            (0, "kwin 6.8-1\nfirefox " + "x" * doctor.OUTPUT_LIMIT, ""),
        ):
            def stream(command, **kwargs):
                kwargs["on_output"](output)
                kwargs["on_error"](errors)
                return code

            with self.subTest(code=code, errors=errors), patch.object(doctor, "run_streamed", side_effect=stream):
                self.assertEqual(doctor._package_versions(("kwin", "firefox"), 1000), {})

    def test_empty_or_invalid_package_lists_do_not_query_the_host(self):
        with patch.object(doctor, "run_streamed") as probe:
            self.assertEqual(doctor._package_versions([], 1000), {})
            with self.assertRaises(ValueError):
                doctor._package_versions(["kwin", "--help"], 1000)
        probe.assert_not_called()

    def test_sync_errors_invalidate_update_counts_even_when_local_versions_are_readable(self):
        def stream(command, **kwargs):
            kwargs["on_error"]('error: example-repo: signature from "Example" is invalid\n')
            kwargs["on_output"]("kwin 6.8-1 -> 6.8-2\n")
            return 0

        with patch.object(doctor, "run_streamed", side_effect=stream):
            self.assertEqual(doctor._probe(["/usr/bin/pacman", "-Qu"], 1000), ("error", ""))

    def test_socket_ownership_and_symlinks(self):
        for socket_mode, parent_mode, socket_uid, parent_uid, expected in (
            (stat.S_IFSOCK | 0o600, stat.S_IFDIR | 0o700, 1000, 1000, True),
            (stat.S_IFLNK | 0o777, stat.S_IFDIR | 0o700, 1000, 1000, False),
            (stat.S_IFSOCK | 0o600, stat.S_IFLNK | 0o700, 1000, 1000, False),
            (stat.S_IFSOCK | 0o600, stat.S_IFDIR | 0o777, 1000, 1000, False),
            (stat.S_IFSOCK | 0o600, stat.S_IFDIR | 0o700, 2000, 1000, False),
            (stat.S_IFSOCK | 0o600, stat.S_IFDIR | 0o700, 1000, 2000, False),
        ):
            with self.subTest(socket_mode=socket_mode, parent_mode=parent_mode, socket_uid=socket_uid), \
                    patch.object(Path, "lstat", side_effect=[
                        SimpleNamespace(st_mode=socket_mode, st_uid=socket_uid),
                        SimpleNamespace(st_mode=parent_mode, st_uid=parent_uid),
                    ]):
                self.assertEqual(doctor._owned_socket(Path("/run/user/1000/bus"), 1000), expected)


class InputEnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.layouts = [["us", "", "English (US)"], ["jp", "", "日本語"]]
        self.overrides = {}

    def probe(self, command):
        self.calls.append(command)
        self.assertEqual(command[:6], ["/usr/bin/busctl", "--user", "--timeout=2",
                                       "--auto-start=no", "--json=short", "call"])
        method = command[9]
        if method in self.overrides:
            return self.overrides[method]
        if method == "NameHasOwner":
            signature, data = "b", [command[-1] != "org.freedesktop.IBus"]
        else:
            signature, data = {
                "getLayoutsList": ("a(sss)", [self.layouts]),
                "getLayout": ("u", [1]),
                "CurrentInputMethodGroup": ("s", ["Default"]),
                "CurrentInputMethod": ("s", ["mozc"]),
                "InputMethodGroupInfo": ("sa(ss)", ["us", [["keyboard-us", ""], ["mozc", "jp"]]]),
            }[method]
        return "ok", json.dumps({"type": signature, "data": data})

    def test_observed_layout_and_current_group_are_separate_from_qualification(self):
        result = collect_input_environment(self.probe, bus_ready=True)
        self.assertEqual(result["keyboard"]["active_index"], 1)
        self.assertEqual(result["keyboard"]["layouts"][1]["long_name"], "日本語")
        fcitx = result["frameworks"]["fcitx5"]
        self.assertTrue(fcitx["owner_observed"])
        self.assertEqual(fcitx["current_engine"], "mozc")
        self.assertEqual(fcitx["enabled_engines"][1], {"name": "mozc", "layout": "jp"})
        self.assertFalse(result["frameworks"]["ibus"]["owner_observed"])
        self.assertEqual(self.calls[-2][-2:], ["s", "Default"])

    def test_no_bus_never_probes_and_unowned_framework_is_not_started(self):
        result = collect_input_environment(self.probe, bus_ready=False)
        self.assertEqual(self.calls, [])
        self.assertIsNone(result["frameworks"]["fcitx5"]["owner_observed"])
        self.overrides["NameHasOwner"] = "ok", '{"type":"b","data":[false]}'
        result = collect_input_environment(self.probe, bus_ready=True)
        self.assertTrue(all(command[9] == "NameHasOwner" for command in self.calls))
        self.assertIsNone(result["keyboard"]["layouts"])

    def test_bad_layouts_or_indices_remain_unknown_without_raw_output(self):
        for method, payload in (
            ("getLayoutsList", {"type": "a(sss)", "data": [[["us", "", "private\nvalue"]]]}),
            ("getLayoutsList", {"type": "a(sss)", "data": [[['us', '', 'x']] * 33]}),
            ("getLayout", {"type": "u", "data": [True]}),
            ("getLayout", {"type": "u", "data": [99]}),
            ("getLayout", {"type": "i", "data": [1]}),
        ):
            with self.subTest(method=method, payload=payload):
                self.overrides = {method: ("ok", json.dumps(payload))}
                result = collect_input_environment(self.probe, bus_ready=True)
                self.assertEqual(result["keyboard"]["state"], "unknown")
                self.assertIsNone(result["keyboard"]["active_index"])
                self.assertNotIn("private", json.dumps(result))

    def test_failed_malformed_or_oversized_responses_do_not_leak(self):
        for response in (("error", "private error"), ("ok", "private malformed"),
                         ("ok", "x" * 16385), ("ok", "[]"),
                         ("ok", '{"type":"b","data":[1]}')):
            with self.subTest(response=response[1][:30]):
                self.overrides = {"NameHasOwner": response}
                result = collect_input_environment(self.probe, bus_ready=True)
                self.assertIsNone(result["keyboard"]["layouts"])
                self.assertIsNone(result["frameworks"]["fcitx5"]["owner_observed"])
                self.assertNotIn("private", json.dumps(result))

    def test_group_or_layout_list_change_cannot_publish_a_mixed_snapshot(self):
        def changing(command):
            if command[9] == "CurrentInputMethodGroup" and any(c[9] == "InputMethodGroupInfo" for c in self.calls):
                return "ok", '{"type":"s","data":["Other"]}'
            if command[9] == "getLayoutsList" and any(c[9] == "getLayout" for c in self.calls):
                return "ok", '{"type":"a(sss)","data":[[["us","","US"]]]}'
            return self.probe(command)
        result = collect_input_environment(changing, bus_ready=True)
        self.assertIsNone(result["keyboard"]["layouts"])
        self.assertIsNone(result["frameworks"]["fcitx5"]["current_group"])
        self.assertIsNone(result["frameworks"]["fcitx5"]["enabled_engines"])


class DoctorOutputTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.parser, _, _ = basaltwater.create_basaltwater_parser()

    def setUp(self):
        self.report = {
            "schema_version": 1,
            "observed_at": "2026-09-14T12:00:00+00:00",
            "capabilities": [
                doctor.CapabilityResult(name, state, reason, "alice", "wayland",
                                        "2026-09-14T12:00:00+00:00").to_dict()
                for name, state, reason in (
                    ("host", "available", "Supported host."),
                    ("desktop.portal", "deferred", "Consent pending."),
                    ("tool.codex", "failed", "Selected tool missing."),
                    ("session.bus", "available", "User bus present."),
                )
            ],
        }

    def run_doctor(self, *options):
        args = self.parser.parse_args(["local", "cachyos-doctor", *options])
        with patch.object(doctor, "collect_cachyos_doctor", return_value=self.report) as collect, \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(run_local_command(args), 0)
        collect.assert_called_once_with()
        return output.getvalue()

    def test_default_json_retains_the_complete_report(self):
        self.assertEqual(json.loads(self.run_doctor("--json")), {**self.report, "ok": True})

    def test_attention_preserves_all_unavailable_records_and_full_counts(self):
        original = json.loads(json.dumps(self.report))
        report = json.loads(self.run_doctor("--attention", "--json"))
        self.assertEqual(report, {
            **original,
            "ok": True,
            "summary": {"total": 4, "available": 2, "deferred": 1, "failed": 1},
            "capabilities": original["capabilities"][1:3],
        })
        self.assertEqual(self.report, original)
        text = self.run_doctor("--attention")
        self.assertIn("4 observations: 2 available (omitted), 1 deferred, 1 failed", text)
        self.assertIn("desktop.portal: deferred — Consent pending.", text)
        self.assertIn("tool.codex: failed — Selected tool missing.", text)
        self.assertNotIn("Supported host", text)
        self.assertNotIn("User bus present", text)

    def test_attention_reports_counts_even_when_nothing_needs_attention(self):
        for capabilities in ([], self.report["capabilities"][:1]):
            with self.subTest(capabilities=capabilities):
                self.report["capabilities"] = capabilities
                report = json.loads(self.run_doctor("--attention", "--json"))
                self.assertEqual(report["capabilities"], [])
                self.assertEqual(report["summary"], {
                    "total": len(capabilities), "available": len(capabilities),
                    "deferred": 0, "failed": 0,
                })
                self.assertEqual(len(self.run_doctor("--attention").splitlines()), 1)


class DoctorTests(unittest.TestCase):
    original_saved_selection = staticmethod(doctor.saved_selection)

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.uid = stack.enter_context(patch.object(doctor.os, "getuid", return_value=1000))
        stack.enter_context(patch.object(doctor.os, "geteuid", return_value=1000))
        self.home = stack.enter_context(tempfile.TemporaryDirectory())

        def desktop_owned(path, observed):
            if path.is_relative_to(self.home):
                # CI creates fixtures as root; model the mocked desktop user's
                # ownership while retaining real file types and permissions.
                fields = list(observed)
                fields[4] = 1000
                return os.stat_result(fields)
            return observed

        original_stat = Path.stat
        original_lstat = Path.lstat
        stack.enter_context(patch.object(
            Path, "stat", autospec=True,
            side_effect=lambda path, *args, **kwargs: desktop_owned(path, original_stat(path, *args, **kwargs)),
        ))
        stack.enter_context(patch.object(
            Path, "lstat", autospec=True,
            side_effect=lambda path: desktop_owned(path, original_lstat(path)),
        ))
        stack.enter_context(patch.object(doctor.pwd, "getpwuid", return_value=SimpleNamespace(pw_name="alice", pw_dir=self.home)))
        self.supported = stack.enter_context(patch.object(doctor, "is_cachyos", return_value=True))
        stack.enter_context(patch.object(doctor.platform, "machine", return_value="x86_64"))
        self.socket = stack.enter_context(patch.object(doctor, "_owned_socket", return_value=True))
        self.probe = stack.enter_context(patch.object(doctor, "_probe", side_effect=self.healthy_probe))
        self.saved_selection = stack.enter_context(patch.object(doctor, "saved_selection", return_value=None))
        stack.enter_context(patch("lib.cachyos_health.collect_host_health", return_value=[]))
        stack.enter_context(patch("lib.cachyos_health.collect_package_config_health", return_value=[]))
        stack.enter_context(patch("lib.cachyos_health.collect_weekly_cleanup_health", return_value=[]))
        stack.enter_context(patch("lib.cachyos_health.collect_network_health", return_value=[]))
        stack.enter_context(patch.dict("os.environ", {
            "XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-0",
            "TOKEN": "secret-value", "DISPLAY": "secret-display",
        }, clear=True))

    def use_saved_selection(self):
        self.saved_selection.side_effect = self.original_saved_selection
        self.saved_selection.return_value = None

    def saved_setup_path(self):
        path = Path(self.home) / ".local/state/basaltwater/cachyos/last-setup.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        # A permissive developer umask must not make the valid fixture's
        # ancestors fail ownership/permission checks before the selected file.
        for directory in path.parents:
            if directory.is_relative_to(self.home):
                directory.chmod(0o700)
        return path

    def assert_invalid_saved_setup_is_reported(self):
        self.use_saved_selection()
        report = doctor.collect_cachyos_doctor()
        records = {item["name"]: item for item in report["capabilities"]}
        configuration = records["configuration.saved-setup"]
        self.assertEqual(configuration["state"], "failed")
        self.assertEqual(configuration["sensitivity"], "metadata")
        self.assertIn("inspect it locally", configuration["reason"])
        self.assertIn("rerun setup", configuration["reason"])
        self.assertIsNone(records["service.t3code"]["selected"])
        serialized = json.dumps(report)
        self.assertNotIn(self.home, serialized)
        self.assertNotIn("private-argument", serialized)
        self.assertNotIn("WEBHOOK_TOKEN", serialized)
        self.assertNotIn("private exception", serialized)
        return report

    def test_missing_saved_setup_is_normal_absence(self):
        self.use_saved_selection()
        report = doctor.collect_cachyos_doctor()
        names = {item["name"] for item in report["capabilities"]}
        self.assertNotIn("configuration.saved-setup", names)
        self.assertIn("service.t3code", names)

    def test_corrupt_and_unsupported_saved_setup_records_are_reported(self):
        path = self.saved_setup_path()
        for contents in (
            '{"arguments":["private-argument","WEBHOOK_TOKEN=secret"]',
            json.dumps({"schema_version": 2, "arguments": ["private-argument"]}),
        ):
            with self.subTest(contents=contents[:20]):
                path.write_text(contents)
                path.chmod(0o600)
                self.assert_invalid_saved_setup_is_reported()

    def test_unsafe_saved_setup_permissions_are_reported(self):
        path = self.saved_setup_path()
        path.write_text(json.dumps({"schema_version": 1, "arguments": ["private-argument"]}))
        path.chmod(0o600)
        for target, mode, restored in ((path, 0o644, 0o600),
                                       (path.parent, 0o770, 0o700),
                                       (path.parent.parent, 0o777, 0o700)):
            with self.subTest(target=target.name), patch("lib.cachyos_refresh.load_saved_setup") as load:
                target.chmod(mode)
                self.assert_invalid_saved_setup_is_reported()
                load.assert_not_called()
            target.chmod(restored)

    def test_saved_setup_read_error_is_reported_without_exception_details(self):
        path = self.saved_setup_path()
        path.write_text("{}")
        path.chmod(0o600)
        self.use_saved_selection()
        with patch("lib.cachyos_refresh.read_json_file", side_effect=PermissionError("private exception WEBHOOK_TOKEN")) as read:
            report = doctor.collect_cachyos_doctor()
        read.assert_called_once_with(str(path), max_bytes=65536)
        records = {item["name"]: item for item in report["capabilities"]}
        self.assertEqual(records["configuration.saved-setup"]["state"], "failed")
        serialized = json.dumps(report)
        self.assertNotIn("private exception", serialized)
        self.assertNotIn("WEBHOOK_TOKEN", serialized)
        self.assertNotIn(self.home, serialized)

    def test_valid_saved_setup_selects_tool_checks(self):
        from lib.config import SetupConfig
        path = self.saved_setup_path()
        config = SetupConfig(host="localhost", username="alice", system_type="agent_cachyos",
                             install_node=True)
        path.write_text("valid saved setup fixture")
        path.chmod(0o600)
        self.use_saved_selection()
        with patch("lib.cachyos_refresh.load_saved_setup", return_value=([], config)), \
                patch.object(doctor.shutil, "which", side_effect=lambda name, **kw: None if name == "shellcheck" else f"/usr/bin/{name}"):
            report = doctor.collect_cachyos_doctor()
        records = {item["name"]: item for item in report["capabilities"]}
        self.assertNotIn("configuration.saved-setup", records)
        self.assertTrue(records["tool.node"]["selected"])
        self.assertEqual(records["tool.node"]["state"], "available")
        self.assertEqual(records["tool.vim"]["state"], "available")
        self.probe.assert_any_call(["/usr/bin/vim", "--version"], 1000)
        self.assertTrue(records["tool.shellcheck"]["selected"])
        self.assertEqual(records["tool.shellcheck"]["state"], "failed")

    def test_explicit_config_skips_invalid_saved_selection(self):
        from lib.config import SetupConfig

        config = SetupConfig(host="localhost", username="alice", system_type="agent_cachyos",
                             install_node=True)
        self.saved_selection.side_effect = AssertionError("saved selection must not be read")
        with patch.object(doctor.shutil, "which", return_value="/usr/bin/node"):
            report = doctor.collect_cachyos_doctor(config=config)
        records = {item["name"]: item for item in report["capabilities"]}
        self.assertNotIn("configuration.saved-setup", records)
        self.assertTrue(records["tool.node"]["selected"])

    def test_attention_summary_counts_invalid_saved_setup_failure(self):
        path = self.saved_setup_path()
        path.write_text("not-json")
        path.chmod(0o600)
        self.use_saved_selection()
        parser, _, _ = basaltwater.create_basaltwater_parser()
        args = parser.parse_args(["local", "cachyos-doctor", "--attention", "--json"])
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(doctor.run_cachyos_doctor(args), 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report["summary"]["failed"], 1)
        self.assertEqual(report["capabilities"][0]["name"], "configuration.saved-setup")

    @staticmethod
    def healthy_probe(command, _uid, *, missing=()):
        if command == DPMS_PROBE:
            return "ok", "dpms mode for screen DP-1: on\n"
        if command[:2] == ["/usr/bin/pacman", "-Qqo"]:
            if command[-1] in {"/usr/bin/t3code", "/opt/t3code-bin/AppRun", "/opt/t3code-bin/t3code"}:
                return "ok", "t3code-bin\n"
            return "ok", Path(command[-1]).name + "\n"
        if command[:3] == ["/usr/bin/pacman", "-Q", "--"]:
            return "ok", "".join(f"{name} 6.0.0-1\n" for name in command[3:] if name not in missing)
        if command[0] == "/usr/bin/busctl":
            return "ok", "b true\n"
        if command[0] == "/usr/bin/systemctl" and "show" in command:
            return "ok", "LoadState=loaded\nActiveState=active\nUnitFileState=enabled\n"
        return "ok", "active\n"

    def test_healthy_prerequisites_never_claim_automation_or_consent(self):
        report = doctor.collect_cachyos_doctor()
        records = {item["name"]: item for item in report["capabilities"]}
        self.assertEqual(records["session.portal"]["state"], "available")
        self.assertEqual(records["package.kwin"]["version"], "6.0.0-1")
        for name in ("browser.playwright", "desktop.portal", "desktop.accessibility"):
            self.assertEqual(records[name]["state"], "deferred")
        self.assertFalse(records["browser.playwright"]["selected"])
        for name in ("desktop.portal", "desktop.accessibility"):
            self.assertIsNone(records[name]["selected"])
            self.assertIn("--native", records[name]["reason"])
        for item in records.values():
            self.assertIsNone(item["last_verified"])
            self.assertIsNone(item["interactive_required"])
            doctor.CapabilityResult.from_dict(item)
        self.assertNotIn("secret", json.dumps(report))

    def test_only_explicit_read_only_commands_are_executed(self):
        doctor.collect_cachyos_doctor()
        for call in self.probe.call_args_list:
            command, uid = call.args
            self.assertEqual(uid, 1000)
            if command == DPMS_PROBE:
                continue
            elif command[0] == "/usr/bin/pacman":
                self.assertEqual(command[1:3], ["-Q", "--"])
                self.assertEqual(command[3:], list(doctor.PACKAGES))
            elif command[0] == "/usr/bin/busctl":
                offset = 6 if "--json=short" in command else 4
                self.assertEqual(command[offset:offset+4], ["org.freedesktop.DBus", "/org/freedesktop/DBus",
                                              "org.freedesktop.DBus", "NameHasOwner"])
            elif "show" in command:
                self.assertEqual(command[:-1], ["/usr/bin/systemctl", "--user", "--no-pager", "show",
                                               "--property=LoadState", "--property=ActiveState", "--property=UnitFileState"])
                self.assertIn(command[-1], ("basaltwater-cachyos-t3.service", "t3code.service"))
            else:
                self.assertEqual(command[:4], ["/usr/bin/systemctl", "--user", "--no-pager", "is-active"])

    def test_selected_automation_dependencies_report_missing_packages_as_failures(self):
        from common.cachyos_steps import CACHYOS_AUTOMATION_PACKAGES
        from lib.config import SetupConfig

        self.probe.side_effect = lambda command, uid: self.healthy_probe(
            command, uid, missing=CACHYOS_AUTOMATION_PACKAGES)
        with patch.object(doctor.shutil, "which", return_value=None):
            for selected in (False, True):
                config = SetupConfig(host="localhost", username="alice", system_type="agent_cachyos",
                                     install_material_maker=selected)
                records = {item["name"]: item for item in doctor.collect_cachyos_doctor(config=config)["capabilities"]}
                for package in CACHYOS_AUTOMATION_PACKAGES:
                    self.assertEqual(records["package." + package]["selected"], selected)
                    self.assertEqual(records["package." + package]["state"], "failed" if selected else "deferred")

    def test_one_inventory_covers_required_packages_even_with_local_commands(self):
        from lib.config import SetupConfig

        config = SetupConfig(host="localhost", username="alice", system_type="agent_cachyos",
                             install_node=True, install_game_dev=True, install_blender=True,
                             install_material_maker=True, lan_access=True)
        self.probe.side_effect = lambda command, uid: self.healthy_probe(
            command, uid, missing={"npm", "ufw", "pacman-contrib"})
        with patch.object(doctor.shutil, "which", side_effect=lambda name, **kw: "/fixture/" + name):
            report = doctor.collect_cachyos_doctor(config=config)
        records = {item["name"]: item for item in report["capabilities"]}
        queries = [call.args[0][3:] for call in self.probe.call_args_list
                   if call.args[0][:3] == ["/usr/bin/pacman", "-Q", "--"]]
        self.assertEqual(len(queries), 1)
        self.assertEqual(len(queries[0]), len(set(queries[0])))
        self.assertIn("material-maker-bin", queries[0])
        self.assertIn("material-maker", queries[0])
        self.assertEqual(records["tool.npm"]["state"], "available")
        for name in ("npm", "ufw", "pacman-contrib"):
            self.assertTrue(records["package." + name]["selected"])
            self.assertEqual(records["package." + name]["state"], "failed")
        for name in ("nodejs", "pnpm", "vim"):
            self.assertNotIn("package." + name, records)
        self.assertEqual(records["package.blender"]["state"], "available")

    def test_selected_game_dependencies_and_modules_are_observed_without_launches(self):
        from common.cachyos_development import GAME_DEV_PACKAGES
        from lib.config import SetupConfig

        def probe(command, uid):
            if command[0] == "/usr/bin/pkg-config":
                return ("error", "") if command[-1] in ("sdl3-image", "sdl3-mixer") else ("ok", "3.4.6\n")
            return self.healthy_probe(command, uid, missing={"sdl3_image"})

        self.probe.side_effect = probe
        config = SetupConfig(host="localhost", username="alice", system_type="agent_cachyos",
                             install_game_dev=True, install_python=True)
        with patch.object(doctor.shutil, "which", return_value="/usr/bin/available"):
            report = doctor.collect_cachyos_doctor(config=config)
        records = {item["name"]: item for item in report["capabilities"]}
        for package in GAME_DEV_PACKAGES:
            self.assertTrue(records["package." + package]["selected"])
        self.assertEqual(records["package.sdl3_image"]["state"], "failed")
        self.assertEqual(records["native.sdl3-image"]["state"], "failed")
        self.assertEqual(records["native.sdl3"]["version"], "3.4.6")
        self.assertEqual(records["native.sdl3-mixer"]["state"], "deferred")
        self.assertIn("npm run bootstrap:linux", records["native.sdl3-mixer"]["reason"])
        self.probe.assert_any_call(
            ["/usr/bin/pkg-config", "--with-path=/usr/local/lib/pkgconfig", "--modversion", "sdl3-mixer"], 1000)
        self.assertNotIn("package.sdl3_mixer", records)
        self.assertEqual(records["tool.xvfb"]["state"], "available")
        self.assertEqual(sum(item["name"] == "tool.python" for item in report["capabilities"]), 1)
        for call in self.probe.call_args_list:
            command = call.args[0]
            if command == DPMS_PROBE:
                continue
            elif command[0] == "/usr/bin/available":
                self.assertEqual(command[1:], ["--version"])
            else:
                self.assertIn(command[0], ("/usr/bin/pkg-config", "/usr/bin/pacman", "/usr/bin/systemctl", "/usr/bin/busctl"))
        for item in records.values():
            doctor.CapabilityResult.from_dict(item)

    def test_antigravity_version_check_uses_agy_without_reporting_sign_in(self):
        from lib.config import SetupConfig

        config = SetupConfig(host="localhost", username="alice", system_type="agent_cachyos",
                             agent_tools=["antigravity"])
        executable = "/fixture/agy"
        version_command = ["/usr/bin/env", "AGY_CLI_DISABLE_AUTO_UPDATE=true", executable, "--version"]
        for output, expected in (("private banner\nagy 1.5.28\n", "1.5.28"), ("private error", None)):
            with self.subTest(output=output), patch.object(
                doctor.shutil, "which", side_effect=lambda name, **kw: executable if name == "agy" else None,
            ):
                self.probe.side_effect = lambda command, uid: (
                    ("ok", output) if command == version_command else self.healthy_probe(command, uid)
                )
                report = doctor.collect_cachyos_doctor(config=config)
            result = next(item for item in report["capabilities"] if item["name"] == "tool.antigravity")
            self.assertEqual(result["state"], "available" if expected else "failed")
            self.assertEqual(result["version"], expected)
            self.assertNotIn("private", json.dumps(result))
            self.assertIn(version_command, [call.args[0] for call in self.probe.call_args_list])

    def test_selected_nvm_reports_missing_and_loadable_installations(self):
        from lib.config import SetupConfig

        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            config = SetupConfig(host="localhost", username="alice", system_type="agent_cachyos", install_node_versions=True)
            with patch.object(doctor.pwd, "getpwuid", return_value=SimpleNamespace(pw_name="alice", pw_dir=temporary)), \
                    patch.object(doctor.shutil, "which", return_value=None), \
                    patch("common.cachyos_development.nvm_script", return_value=home / ".nvm/nvm.sh"), \
                    patch.dict("os.environ", {"NVM_DIR": ""}):
                missing = doctor.collect_cachyos_doctor(config=config)
                self.assertEqual(next(item for item in missing["capabilities"] if item["name"] == "tool.nvm")["state"], "failed")
                (home / ".nvm").mkdir()
                (home / ".nvm/nvm.sh").write_text("# fixture\n")
                self.probe.side_effect = lambda command, uid: ("ok", "0.40.6\n") if command[0] == "/usr/bin/env" else self.healthy_probe(command, uid)
                report = doctor.collect_cachyos_doctor(config=config)
                nvm = next(item for item in report["capabilities"] if item["name"] == "tool.nvm")
                self.assertEqual(nvm["state"], "available")
                self.assertEqual(nvm["version"], "0.40.6")
                self.assertNotIn(temporary, json.dumps(report))

    def test_selected_compiler_versions_exclude_raw_output_and_graphics_launches(self):
        from common.cachyos_development import GAME_DEV_COMMANDS
        from lib.config import SetupConfig

        config = SetupConfig(host="localhost", username="alice", system_type="agent_cachyos",
                             agent_tools=[], install_game_dev=True)
        outputs = {
            "cc": ("ok", "cc (GCC) 16.2.1\nprivate compiler path\n"),
            "clang": ("ok", "clang version 23.1.1\nInstalledDir: /private/compiler\n"),
            "clang-format": ("ok", "clang-format version 23.1.1\n"),
            "clang-tidy": ("ok", "LLVM (http://llvm.org/):\n  LLVM version 23.1.1\n"),
            "llvm-symbolizer": ("error", "failed tool 23.1.1 with private error\n"),
        }
        self.probe.side_effect = lambda command, uid: outputs.get(
            Path(command[0]).name, self.healthy_probe(command, uid))
        with patch.object(doctor.shutil, "which", side_effect=lambda name, **kw: "/fixture/" + name):
            report = doctor.collect_cachyos_doctor(config=config)
        records = {item["name"]: item for item in report["capabilities"]}
        for command in doctor.DEVELOPMENT_VERSION_COMMANDS:
            self.assertEqual(records["tool." + command]["state"], "available")
            self.assertEqual(records["tool." + command]["version"],
                             "16.2.1" if command == "cc" else None if command == "llvm-symbolizer" else "23.1.1")
        probed = [call.args[0] for call in self.probe.call_args_list if call.args[0][0].startswith("/fixture/")]
        for command in GAME_DEV_COMMANDS:
            with self.subTest(command=command):
                self.assertEqual(["/fixture/" + command, "--version"] in probed,
                                 command in doctor.DEVELOPMENT_VERSION_COMMANDS)
        self.assertNotIn("private", json.dumps(report))
        config.install_game_dev = False
        self.probe.reset_mock()
        with patch.object(doctor.shutil, "which", side_effect=lambda name, **kw: "/fixture/" + name):
            doctor.collect_cachyos_doctor(config=config)
        self.assertFalse(any(Path(call.args[0][0]).name in doctor.DEVELOPMENT_VERSION_COMMANDS
                             for call in self.probe.call_args_list))

    def test_version_tokens_remain_unknown_when_unparseable_or_outside_probe_prefix(self):
        for status, output, expected in (
            ("ok", "clang version 23.1.1", "23.1.1"),
            ("ok", "custom build", None),
            ("ok", "x" * 512 + " 23.1.1", None),
            ("ok", "version ２３.１.１", None),
            ("error", "clang version 23.1.1", None),
            ("output-limit", "clang version 23.1.1", None),
        ):
            with self.subTest(status=status, output=output[:40]):
                self.assertEqual(doctor._observed_version(status, output), expected)

    def test_selected_native_commands_are_checked_without_launching_them(self):
        from lib.config import SetupConfig

        config = SetupConfig(host="localhost", username="alice", system_type="agent_cachyos",
                             agent_tools=[], install_av_tools=True, install_gl_tools=True,
                             install_audio_tools=True,
                             install_blender=True, install_sysadmin_tools=True,
                             install_butler=True, install_steamcmd=True, install_moonlight=True)
        # Package queries succeed, but missing executables must still fail.
        missing = {"ffprobe", "apitrace", "blender", "tcpdump", "butler", "moonlight", "pw-record", "wpctl"}
        with patch.object(doctor.shutil, "which", side_effect=lambda cmd, **kw: None if cmd in missing else "/fixture/" + cmd):
            report = doctor.collect_cachyos_doctor(config=config)
        records = {item["name"]: item for item in report["capabilities"]}
        for command in missing:
            self.assertEqual(records["tool." + command]["state"], "failed")
            self.assertTrue(records["tool." + command]["selected"])
        for command in ("ffmpeg", "magick", "exiftool", "glxinfo", "vulkaninfo", "steamcmd", "nmap",
                        "sox", "soxi", "pactl", "pw-cli"):
            self.assertEqual(records["tool." + command]["state"], "available")
            self.assertIsNone(records["tool." + command]["version"])
        self.assertEqual(records["package.blender"]["state"], "available")
        self.assertTrue(records["package.sox"]["selected"])
        for call in self.probe.call_args_list:
            if call.args[0] == DPMS_PROBE:
                continue
            self.assertIn(call.args[0][0], ("/usr/bin/pacman", "/usr/bin/systemctl", "/usr/bin/busctl",
                                          "/fixture/git", "/fixture/rg", "/fixture/vim", "/fixture/shellcheck"))

    def test_setup_search_path_finds_local_providers_and_detects_shadowed_publishers(self):
        from lib.config import SetupConfig

        config = SetupConfig(host="localhost", username="alice", system_type="agent_cachyos",
                             agent_tools=["opencode"], install_steamcmd=True)
        home = Path(self.home)
        provider = home / ".opencode/bin/opencode"
        shadow = home / ".local/bin/steamcmd"
        system = home / "bin/steamcmd"
        for executable in (provider, shadow, system):
            executable.parent.mkdir(parents=True)
            executable.touch()
            executable.chmod(0o755)

        def probe(command, uid):
            if command == ["/usr/bin/pacman", "-Qqo", "--", str(shadow)]:
                return "ok", "private-other-owner\n"
            return self.healthy_probe(command, uid)

        self.probe.side_effect = probe
        with patch.dict(os.environ, {"PATH": str(system.parent)}):
            report = doctor.collect_cachyos_doctor(config=config)
        records = {item["name"]: item for item in report["capabilities"]}
        self.assertEqual(records["tool.opencode"]["state"], "available")
        self.probe.assert_any_call([str(provider), "--version"], 1000)
        self.assertEqual(records["software.steamcmd"]["state"], "available")
        self.assertEqual(records["tool.steamcmd"]["state"], "failed")
        self.assertIn("ownership", records["tool.steamcmd"]["reason"])
        self.assertNotIn(self.home, json.dumps(report))
        self.assertNotIn("private-other-owner", json.dumps(report))
        self.assertFalse(any(Path(call.args[0][0]).name == "steamcmd" for call in self.probe.call_args_list))

    def test_power_state_stays_visible_without_waking_displays(self):
        for power, expected in (("on", "available"), ("off", "deferred"), ("unknown", "deferred")):
            def probe(command, uid):
                if command == DPMS_PROBE:
                    return "ok", f"dpms mode for screen DP-1: {power}\n"
                return self.healthy_probe(command, uid)
            self.probe.side_effect = probe
            report = doctor.collect_cachyos_doctor()
            record = next(row for row in report["capabilities"] if row["name"] == "session.display-power")
            with self.subTest(power=power):
                self.assertEqual(record["state"], expected)
                self.assertIn("DPMS " + power, record["reason"])
                self.assertFalse(any(call.args[0][-2:] == ["--dpms", "on"] for call in self.probe.call_args_list))

    def test_unselected_native_commands_are_not_required_and_overlaps_are_unique(self):
        from lib.config import SetupConfig

        config = SetupConfig(host="localhost", username="alice", system_type="agent_cachyos")
        with patch.object(doctor.shutil, "which", return_value=None):
            records = {item["name"] for item in doctor.collect_cachyos_doctor(config=config)["capabilities"]}
        for command in ("ffprobe", "apitrace", "blender", "steamcmd", "tcpdump", "sox", "pactl", "wpctl"):
            self.assertNotIn("tool." + command, records)
        config.install_game_dev = config.install_gl_tools = True
        with patch.object(doctor.shutil, "which", return_value=None):
            report = doctor.collect_cachyos_doctor(config=config)
        names = [item["name"] for item in report["capabilities"]]
        self.assertEqual(names.count("tool.glxinfo"), 1)
        self.assertEqual(len(names), len(set(names)))

    def test_remmina_protocol_dependencies_follow_the_selection(self):
        from common.cachyos_steps import CACHYOS_REMMINA_PACKAGES
        from lib.config import SetupConfig

        self.probe.side_effect = lambda command, uid: self.healthy_probe(
            command, uid, missing=CACHYOS_REMMINA_PACKAGES)
        for selected in (False, True):
            config = SetupConfig(host="localhost", username="alice", system_type="agent_cachyos",
                                 install_remmina=selected)
            with patch.object(doctor.shutil, "which", return_value=None):
                records = {item["name"]: item for item in doctor.collect_cachyos_doctor(config=config)["capabilities"]}
            for package in CACHYOS_REMMINA_PACKAGES:
                if selected:
                    self.assertEqual(records["package." + package]["state"], "failed")
                    self.assertTrue(records["package." + package]["selected"])
                else:
                    self.assertNotIn("package." + package, records)

    def test_desktop_package_does_not_require_managed_web_service(self):
        def probe(command, uid):
            if command[-1] == "basaltwater-cachyos-t3.service":
                return "ok", "LoadState=loaded\nActiveState=inactive\nUnitFileState=disabled\n"
            return self.healthy_probe(command, uid)
        self.probe.side_effect = probe
        records = {item["name"]: item for item in doctor.collect_cachyos_doctor()["capabilities"]}
        self.assertEqual(records["package.t3code-bin"]["state"], "available")
        self.assertEqual(records["service.t3code"]["state"], "deferred")
        self.assertIn("Selection may be unknown", records["service.t3code"]["reason"])

    def test_selected_desktop_includes_storage_metadata(self):
        from lib.config import SetupConfig

        config = SetupConfig(host="localhost", username="alice", system_type="agent_cachyos",
                             t3code_desktop=True, agent_tools=["codex"])
        with tempfile.TemporaryDirectory() as home, \
                patch.object(doctor.pwd, "getpwuid", return_value=SimpleNamespace(pw_name="alice", pw_dir=home)), \
                patch.object(doctor.shutil, "which", return_value=None), \
                patch("lib.cachyos_health.collect_t3_storage_health", return_value=[
                    ("security.t3-storage", "failed", "Unsafe permissions.")]) as storage:
            records = {item["name"]: item for item in doctor.collect_cachyos_doctor(config=config)["capabilities"]}
        storage.assert_called_once_with(Path(home), 1000)
        self.assertEqual(records["security.t3-storage"]["state"], "failed")
        self.assertTrue(records["security.t3-storage"]["selected"])
        self.assertEqual(records["startup.t3code-desktop"]["state"], "failed")
        self.assertTrue(records["startup.t3code-desktop"]["selected"])
        self.assertEqual(records["tool.t3code"]["state"], "failed")
        self.assertEqual(records["service.t3code"]["state"], "failed")
        self.assertIn("desktop mode", records["service.t3code"]["reason"])

    def test_desktop_login_startup_observation_does_not_launch_app(self):
        from lib.config import SetupConfig

        config = SetupConfig(host="localhost", username="alice", system_type="agent_cachyos",
                             t3code_desktop=True, agent_tools=["codex"])
        self.probe.side_effect = lambda cmd, uid: (
            ("ok", "LoadState=not-found\nActiveState=inactive\nUnitFileState=\n")
            if cmd[-1] == "basaltwater-cachyos-t3.service" else self.healthy_probe(cmd, uid)
        )
        with tempfile.TemporaryDirectory() as home, \
                patch.object(doctor.pwd, "getpwuid", return_value=SimpleNamespace(pw_name="alice", pw_dir=home)), \
                patch.object(doctor.shutil, "which", side_effect=lambda cmd, **kw: cmd if Path(cmd).name in {"t3code", "AppRun"} else None), \
                patch("common.cachyos_t3_desktop.collect_autostart_health", return_value=("available", "Login startup configured.")) as startup:
            records = {item["name"]: item for item in doctor.collect_cachyos_doctor(config=config)["capabilities"]}
        startup.assert_called_once_with(Path(home))
        self.assertEqual(records["startup.t3code-desktop"]["state"], "available")
        self.assertEqual(records["startup.t3code-web"]["state"], "available")
        self.assertEqual(records["tool.t3code"]["state"], "available")
        self.assertEqual(records["service.t3code"]["state"], "deferred")
        for path in ("/usr/bin/t3code", "/opt/t3code-bin/AppRun", "/opt/t3code-bin/t3code"):
            self.probe.assert_any_call(["/usr/bin/pacman", "-Qqo", "--", path], 1000)
            self.assertFalse(any(call.args[0][0] == path for call in self.probe.call_args_list))

    def test_desktop_launcher_alone_does_not_establish_desktop_health(self):
        from lib.config import SetupConfig

        config = SetupConfig(host="localhost", username="alice", system_type="agent_cachyos",
                             t3code_desktop=True, agent_tools=["codex"])
        binary = "/opt/t3code-bin/t3code"
        for fault in ("missing", "wrong owner", "timeout"):
            def probe(cmd, uid):
                if cmd == ["/usr/bin/pacman", "-Qqo", "--", binary]:
                    return ("timeout", "t3code-bin") if fault == "timeout" else ("ok", "private-output")
                return self.healthy_probe(cmd, uid)

            self.probe.side_effect = probe
            with self.subTest(fault=fault), patch.object(
                doctor.shutil, "which", side_effect=lambda cmd, **kw: None if cmd == binary and fault == "missing" else cmd,
            ):
                report = doctor.collect_cachyos_doctor(config=config)
                tool = next(item for item in report["capabilities"] if item["name"] == "tool.t3code")
                self.assertEqual(tool["state"], "failed")
                self.assertIn(binary, tool["reason"])
                self.assertIn("missing" if fault == "missing" else "ownership", tool["reason"])
                self.assertNotIn("private-output", str(report))

    def test_active_upstream_t3_service_conflicts_with_selected_desktop_or_web(self):
        from lib.config import SetupConfig

        with patch.object(doctor.shutil, "which", return_value=None):
            for mode in ({"t3code_desktop": True}, {"web_interfaces": ["t3code"]}):
                config = SetupConfig(host="localhost", username="alice", system_type="agent_cachyos",
                                     agent_tools=["codex"], **mode)
                records = {item["name"]: item for item in doctor.collect_cachyos_doctor(config=config)["capabilities"]}
                self.assertEqual(records["service.t3code-upstream"]["state"], "failed")
                self.assertIn("original installer", records["service.t3code-upstream"]["reason"])

    def test_t3_login_startup_is_independent_of_current_activity(self):
        from lib.config import SetupConfig

        for web, active, enabled, service, startup in (
            (True, "active", "disabled", "available", "failed"),
            (True, "active", "enabled-runtime", "available", "failed"),
            (True, "inactive", "enabled", "failed", "available"),
            (False, "inactive", "enabled", "deferred", "failed"),
            (False, "active", "disabled", "failed", "available"),
        ):
            def probe(cmd, uid):
                if cmd[-1] == "basaltwater-cachyos-t3.service":
                    return "ok", f"LoadState=loaded\nActiveState={active}\nUnitFileState={enabled}\n"
                if cmd[-1] == "t3code.service":
                    return "ok", "LoadState=loaded\nActiveState=inactive\nUnitFileState=disabled\n"
                return self.healthy_probe(cmd, uid)

            self.probe.side_effect = probe
            config = SetupConfig(host="localhost", username="alice", system_type="agent_cachyos",
                                 agent_tools=["codex"], t3code_desktop=not web, web_interfaces=["t3code"] if web else [])
            with self.subTest(web=web, active=active, enabled=enabled), patch.object(doctor.shutil, "which", return_value=None):
                records = {item["name"]: item for item in doctor.collect_cachyos_doctor(config=config)["capabilities"]}
                self.assertEqual(records["service.t3code"]["state"], service)
                self.assertEqual(records["startup.t3code-web"]["state"], startup)
                self.assertIs(records["startup.t3code-web"]["selected"], web)
                self.assertEqual(records["service.t3code-upstream"]["state"], "failed")
                self.assertIn("original installer", records["service.t3code-upstream"]["reason"])

    def test_unverified_t3_state_does_not_claim_inactivity_or_publish_output(self):
        from lib.config import SetupConfig

        config = SetupConfig(host="localhost", username="alice", system_type="agent_cachyos",
                             agent_tools=["codex"], web_interfaces=["t3code"])
        for bus in (False, True):
            self.socket.return_value = bus
            self.probe.reset_mock()
            self.probe.side_effect = lambda *_: ("ok", "LoadState=loaded\nActiveState=active\n"
                                                        "UnitFileState=enabled\nUnitFileState=private-value\n")
            with self.subTest(bus=bus), patch.object(doctor.shutil, "which", return_value=None):
                report = doctor.collect_cachyos_doctor(config=config)
                records = {item["name"]: item for item in report["capabilities"]}
                for key in ("service.t3code", "service.t3code-upstream", "startup.t3code-web"):
                    self.assertEqual(records[key]["state"], "deferred")
                    self.assertNotIn("inactive", records[key]["reason"])
                self.assertNotIn("private-value", json.dumps(report))
                if not bus:
                    self.assertFalse(any(call.args[0][0] == "/usr/bin/systemctl" for call in self.probe.call_args_list))

    def test_pending_t3_activation_is_reported_even_with_active_web_service(self):
        from common.cachyos_steps import _MARKER
        from lib.config import SetupConfig

        self.saved_selection.return_value = SetupConfig(
            host="localhost", username="alice", system_type="agent_cachyos",
            agent_tools=["codex"], web_interfaces=["t3code"],
        )
        path = Path(self.home) / ".local/share/basaltwater/cachyos-t3/pending-completion.json"
        path.parent.mkdir(parents=True)
        record = {"owner": _MARKER, "request": "a" * 32, "mode": "web",
                  "candidate": "private-candidate", "content": "private-unit", "url": "private-url"}
        path.write_text(json.dumps(record))
        path.chmod(0o600)
        for mode, expected in (("web", "deferred"), (["web"], "failed")):
            with self.subTest(mode=mode), patch.object(doctor.shutil, "which", return_value=None):
                contents = json.dumps({**record, "mode": mode})
                path.write_text(contents)
                report = doctor.collect_cachyos_doctor()
                records = {item["name"]: item for item in report["capabilities"]}
                self.assertEqual(records["service.t3code"]["state"], "available")
                self.assertEqual(records["configuration.t3-completion"]["state"], expected)
                self.assertTrue(records["configuration.t3-completion"]["selected"])
                self.assertNotIn("private-", json.dumps(report))
                self.assertEqual(path.read_text(), contents)
        with patch.object(doctor.shutil, "which", return_value=None), \
                patch("common.cachyos_t3.read_json_file", side_effect=FileNotFoundError):
            report = doctor.collect_cachyos_doctor()
        self.assertNotIn("configuration.t3-completion", {item["name"] for item in report["capabilities"]})
        path.unlink()
        with patch.object(doctor.shutil, "which", return_value=None):
            report = doctor.collect_cachyos_doctor()
        self.assertNotIn("configuration.t3-completion", {item["name"] for item in report["capabilities"]})

    def test_selected_sunshine_includes_service_and_encoding_observations(self):
        from lib.config import SetupConfig

        config = SetupConfig(host="localhost", username="alice", system_type="agent_cachyos", install_sunshine=True)
        with patch.object(doctor.shutil, "which", return_value=None), \
                patch("lib.cachyos_health.collect_sunshine_health", return_value=[
                    ("service.sunshine", "failed", "Sunshine service failed.")]) as sunshine:
            records = {item["name"]: item for item in doctor.collect_cachyos_doctor(config=config)["capabilities"]}
        sunshine.assert_called_once_with(doctor._probe, 1000, bus_ready=True)
        self.assertEqual(records["service.sunshine"]["state"], "failed")
        self.assertTrue(records["service.sunshine"]["selected"])

    def test_webhook_observations_use_local_receipts_without_sending(self):
        from lib.config import SetupConfig

        config = SetupConfig(host="localhost", username="alice", system_type="agent_cachyos",
                             notify_specs=[["webhook", "https://receiver.example/private_hook"]])
        with patch.object(doctor.shutil, "which", return_value=None), \
                patch("lib.notifications._open_webhook_request") as send, \
                patch("lib.cachyos_notification_state.collect_notification_health") as receipt:
            for state in ("available", "failed", "deferred"):
                receipt.return_value = (state, "Local delivery evidence.")
                records = {item["name"]: item for item in doctor.collect_cachyos_doctor(config=config)["capabilities"]}
                self.assertEqual(records["notifications.webhook"]["state"], state)
                self.assertTrue(records["notifications.webhook"]["selected"])
                self.assertNotIn("private_hook", json.dumps(records))
                receipt.assert_called_with(config)
            receipt.reset_mock()
            config.notify_specs = None
            records = {item["name"]: item for item in doctor.collect_cachyos_doctor(config=config)["capabilities"]}
            self.assertNotIn("notifications.webhook", records)
            receipt.assert_not_called()
            send.assert_not_called()

    def test_unsupported_host_and_root_do_not_probe(self):
        self.supported.return_value = False
        report = doctor.collect_cachyos_doctor()
        self.assertEqual(report["capabilities"][0]["state"], "deferred")
        self.probe.assert_not_called()
        self.socket.assert_not_called()
        self.supported.return_value = True
        self.uid.return_value = 0
        doctor.collect_cachyos_doctor()
        self.probe.assert_not_called()

    def test_missing_bus_does_not_connect_or_activate_services(self):
        self.socket.return_value = False
        report = doctor.collect_cachyos_doctor()
        self.assertTrue(all(call.args[0][0] == "/usr/bin/pacman" for call in self.probe.call_args_list))
        self.assertTrue(all(item["state"] == "deferred" for item in report["capabilities"]
                            if item["name"].startswith("session.")))

    def test_hostile_display_path_is_not_inspected(self):
        with patch.dict("os.environ", {"WAYLAND_DISPLAY": "/private/secret"}):
            doctor.collect_cachyos_doctor()
        self.socket.assert_called_once_with(Path("/run/user/1000/bus"), 1000)

    def test_package_output_is_allowlisted_and_bounded(self):
        self.probe.return_value = ("ok", "kwin private-secret\nTOKEN=secret")
        self.probe.side_effect = None
        serialized = json.dumps(doctor.collect_cachyos_doctor())
        self.assertNotIn("private-secret", serialized)
        self.assertNotIn("TOKEN", serialized)

    def test_cli_json_is_parseable_and_needs_no_root_or_setup(self):
        parser, _, _ = basaltwater.create_basaltwater_parser()
        args = parser.parse_args(["local", "cachyos-doctor", "--json"])
        with patch("sys.stdout", new_callable=io.StringIO) as output, \
                patch("lib.local_cli._run_step") as mutate:
            self.assertEqual(run_local_command(args), 0)
        self.assertEqual(json.loads(output.getvalue())["schema_version"], 1)
        mutate.assert_not_called()

    def test_main_doctor_bypasses_distribution_prompt_and_emits_only_json(self):
        with patch("sys.argv", ["basaltwater", "local", "cachyos-doctor", "--json"]), \
                patch("sys.stdout", new_callable=io.StringIO) as output, \
                patch.object(basaltwater, "confirm_unsupported_environment") as confirm, \
                patch("lib.local_cli._run_step") as mutate:
            self.assertEqual(basaltwater.main(), 0)
        self.assertEqual(json.loads(output.getvalue())["schema_version"], 1)
        confirm.assert_not_called()
        mutate.assert_not_called()

    def test_main_mutating_local_command_keeps_distribution_guard(self):
        with patch("sys.argv", ["basaltwater", "local", "update"]), \
                patch.object(basaltwater, "confirm_unsupported_environment", return_value=False) as confirm, \
                patch.object(basaltwater, "run_local_command") as dispatch:
            self.assertEqual(basaltwater.main(), 1)
        confirm.assert_called_once_with("local maintenance")
        dispatch.assert_not_called()

    def test_single_native_browser_is_detected_without_claiming_automation(self):
        def probe(command, uid):
            if command[:3] == ["/usr/bin/pacman", "-Q", "--"]:
                self.assertIn(package, command[3:])
                return "ok", f"{package} {version}\n"
            return self.healthy_probe(command, uid)

        self.probe.side_effect = probe
        for package, version in (("chromium", "123.0-1"), ("brave-bin", "1:1.2.3-1"),
                                 ("brave-origin-bin", "1:1.2.3-1"), ("librewolf", "162.0.1_1-3.1"),
                                 ("librewolf-bin", "161.0-1")):
            with self.subTest(package=package):
                records = {item["name"]: item for item in doctor.collect_cachyos_doctor()["capabilities"]}
                self.assertEqual(records["browser.native"]["state"], "available")
                self.assertIsNone(records["browser.native"]["selected"])
                self.assertEqual(records["package." + package]["version"], version)
                self.assertEqual(records["package.firefox"]["state"], "deferred")
                self.assertEqual(records["browser.playwright"]["state"], "deferred")


if __name__ == "__main__":
    unittest.main()
