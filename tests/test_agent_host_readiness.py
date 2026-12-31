"""Tests for resource-aware agent host diagnostics."""

from __future__ import annotations

from contextlib import redirect_stdout
from io import StringIO
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from lib.agent.cli import (
    _maintenance_status,
    _print_host_check,
    _read_memory_capacity_bytes,
    _read_meminfo,
    _sample_swap_activity,
    inspect_host_readiness,
)
from lib.types import BYTES_PER_GB, BYTES_PER_MB
from lib.agent.storage import CodexCleanupResult
from lib.agent.storage_inventory import inspect_host_storage
from lib.agent.readiness import build_agent_readiness_record


class _DiskUsage:
    def __init__(self, total: int, used: int, free: int) -> None:
        self.total = total
        self.used = used
        self.free = free


class TestAgentHostReadiness(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch("lib.agent.cli.inspect_workload_limits", return_value={}))
        self.github = self.enterContext(patch("lib.github_api.github_credential_readiness", return_value=("ready", None)))
        sampler = patch("lib.agent.cli._sample_swap_activity", return_value={"status": "idle"})
        self.swap_sample = sampler.start()
        self.addCleanup(sampler.stop)
        self.saved_result = self.enterContext(patch("lib.maintenance_results.saved_result", return_value=None))

    def test_missing_github_login_is_an_optional_readiness_warning(self):
        self.github.return_value = ("missing", "No GitHub credential found")
        with tempfile.TemporaryDirectory() as home:
            result = inspect_host_readiness(home)
        self.assertEqual(result["github_credential"], "missing")
        self.assertIn("No GitHub credential found", result["warnings"])

    def systemd_query(self, properties):
        def run(command):
            self.assertEqual(command[:2], ["systemctl", "show"])
            requested = command[-1].removeprefix("--property=").split(",")
            blocks = []
            for unit in reversed(command[2:-2]):
                fields = properties(unit, requested)
                if not fields:
                    continue
                if unit.endswith(".timer") and fields.get("LoadState") == "loaded":
                    fields.setdefault("Unit", unit.removesuffix(".timer") + ".service")
                fields["Id"] = unit
                blocks.append("\n".join(f"{key}={value}" for key, value in fields.items() if key in requested))
            return subprocess.CompletedProcess(command, 0, "\n\n".join(blocks), "")
        return patch("lib.agent.cli._run_check", side_effect=run)

    def test_swap_warning_uses_activity_and_available_memory(self) -> None:
        for status, available, expected in (
            ("idle", 3 * BYTES_PER_GB, False),
            ("active", 3 * BYTES_PER_GB, True),
            ("unknown", 3 * BYTES_PER_GB, True),
            ("idle", 0, True),
        ):
            with self.subTest(status=status, available=available), tempfile.TemporaryDirectory() as home:
                self.swap_sample.return_value = {"status": status}
                with (
                    patch("lib.agent.cli._read_meminfo", return_value={
                        "MemTotal": 4 * BYTES_PER_GB, "MemAvailable": available,
                        "SwapTotal": 4 * BYTES_PER_GB, "SwapFree": BYTES_PER_GB,
                    }),
                    patch("lib.agent.cli._read_memory_capacity_bytes", return_value=0),
                    patch("lib.agent.cli._agent_storage_inventory", return_value={"paths": {}, "size_bytes": {}, "codex_release_count": 0}),
                    patch("lib.agent.cli._systemd_properties", return_value={}),
                    patch("lib.agent.cli._maintenance_status", return_value={"units": {}, "warnings": [], "errors": []}),
                    patch("lib.agent.cli.inspect_agent_maintenance", return_value={"status": "inactive"}),
                    patch("lib.agent.cli.shutil.disk_usage", return_value=_DiskUsage(32 * BYTES_PER_GB, 8 * BYTES_PER_GB, 24 * BYTES_PER_GB)),
                    patch("lib.agent.cli.os.path.exists", return_value=False),
                ):
                    result = inspect_host_readiness(home)
                self.assertEqual(bool(result["warnings"]), expected)
                self.assertEqual(result["memory"]["available_bytes"], available)
                self.assertEqual(result["memory"]["swap_activity"]["status"], status)

    def test_swap_sampler_uses_deltas_and_handles_missing_or_reset_counters(self) -> None:
        for after, status in (
            ("pswpin 50000\npswpout 90000\n", "idle"),
            ("pswpin 50004\npswpout 90001\n", "active"),
            ("pswpin 1\npswpout 1\n", "unknown"),
            ("pswpin invalid\n", "unknown"),
        ):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory:
                path = os.path.join(directory, "vmstat")
                def write(content):
                    with open(path, "w", encoding="utf-8") as stream:
                        stream.write(content)
                write("pswpin 50000\npswpout 90000\n")
                with patch("lib.agent.cli.time.sleep", side_effect=lambda _: write(after)), patch("lib.agent.cli.time.monotonic", side_effect=[10, 11]):
                    result = _sample_swap_activity(path)
                self.assertEqual(result["status"], status)
                if status == "active":
                    self.assertEqual((result["pages_in"], result["pages_out"]), (4, 1))
        with patch("builtins.open", side_effect=OSError):
            self.assertEqual(_sample_swap_activity(), {"status": "unknown"})

    def test_codex_release_warning_respects_active_and_rollback_retention(self) -> None:
        for retention, expected in (
            (CodexCleanupResult(found=('current', 'active', 'rollback'),
                                retained=('current', 'active', 'rollback'), active=('active',)), []),
            (CodexCleanupResult(selected=('unused',)), ['unused Codex standalone releases exceed retention policy']),
            (CodexCleanupResult(errors=('unreadable process inventory',)),
             ['Codex standalone release retention could not be inspected']),
            (CodexCleanupResult(skipped=('unknown',)),
             ['unrecognized Codex standalone release entries require inspection']),
        ):
            with (
                self.subTest(retention=retention),
                tempfile.TemporaryDirectory() as home,
                patch("lib.agent.cli._read_meminfo", return_value={"MemTotal": 4 * BYTES_PER_GB}),
                patch("lib.agent.cli._read_memory_capacity_bytes", return_value=0),
                patch("lib.agent.cli._agent_storage_inventory", return_value={
                    "paths": {}, "size_bytes": {}, "codex_release_count": 3,
                }),
                patch("lib.agent.cli.cleanup_codex_standalone_releases", return_value=retention) as inspect,
                patch("lib.agent.cli._systemd_properties", return_value={}),
                patch("lib.agent.cli._maintenance_status", return_value={"units": {}, "warnings": [], "errors": []}),
                patch("lib.agent.cli.inspect_agent_maintenance", return_value={"status": "inactive"}),
                patch("lib.agent.cli.shutil.disk_usage", return_value=_DiskUsage(
                    32 * BYTES_PER_GB, 8 * BYTES_PER_GB, 24 * BYTES_PER_GB)),
                patch("lib.agent.cli.os.path.exists", return_value=False),
            ):
                result = inspect_host_readiness(home)
                self.assertEqual(result['warnings'], expected)
                self.assertTrue(result['healthy'])
                inspect.assert_called_once_with(home, os.stat(home).st_uid, dry_run=True)

    def test_separate_root_capacity_is_checked_and_retained_without_home_paths(self) -> None:
        healthy = _DiskUsage(32 * BYTES_PER_GB, 8 * BYTES_PER_GB, 24 * BYTES_PER_GB)
        for root_disk, status, message in (
            (_DiskUsage(32 * BYTES_PER_GB, 31 * BYTES_PER_GB, BYTES_PER_GB), "error", "root filesystem has critical free-space pressure"),
            (_DiskUsage(8 * BYTES_PER_GB, 6 * BYTES_PER_GB, 2 * BYTES_PER_GB), "warning", "root filesystem has low free-space headroom"),
            (_DiskUsage(100 * BYTES_PER_GB, 75 * BYTES_PER_GB, 19 * BYTES_PER_GB), "warning", "root filesystem has low free-space headroom"),
            (_DiskUsage(100 * BYTES_PER_GB, 85 * BYTES_PER_GB, 10 * BYTES_PER_GB), "error", "root filesystem has critical free-space pressure"),
            (_DiskUsage(0, 0, 0), "warning", "root filesystem usage could not be inspected"),
            (OSError("unavailable"), "warning", "root filesystem usage could not be inspected"),
        ):
            with (
                self.subTest(status=status, message=message),
                tempfile.TemporaryDirectory() as home,
                patch("lib.agent.cli._read_meminfo", return_value={"MemTotal": 4 * BYTES_PER_GB}),
                patch("lib.agent.cli._read_memory_capacity_bytes", return_value=0),
                patch("lib.agent.cli._agent_storage_inventory", return_value={"paths": {}, "size_bytes": {}, "codex_release_count": 0}),
                patch("lib.agent.cli._systemd_properties", return_value={}),
                patch("lib.agent.cli._maintenance_status", return_value={"units": {}, "warnings": [], "errors": []}),
                patch("lib.agent.cli.inspect_agent_maintenance", return_value={"status": "inactive"}),
                patch("lib.agent.cli.shutil.disk_usage", side_effect=[healthy, root_disk]) as usage,
                patch("lib.agent.cli.os.path.exists", return_value=False),
            ):
                result = inspect_host_readiness(home)
                record = build_agent_readiness_record([], [result], trigger="manual", boot_id_path=os.path.join(home, "missing-boot"))
            self.assertEqual([call.args[0] for call in usage.call_args_list], [home, "/"])
            self.assertEqual(result["disk"]["free_bytes"], 24 * BYTES_PER_GB)
            self.assertEqual(result["status"], status)
            self.assertEqual(result["healthy"], status != "error")
            self.assertIn(message, result["errors"] if status == "error" else result["warnings"])
            saved_disk = record["capabilities"][0]["disk"]
            self.assertNotIn("path", saved_disk)
            self.assertEqual(saved_disk["root_filesystem"], result["disk"]["root_filesystem"])
            if isinstance(root_disk, OSError) or not root_disk.total:
                self.assertEqual(saved_disk["root_filesystem"], {"available": False})
            else:
                self.assertEqual(saved_disk["root_filesystem"]["free_bytes"], root_disk.free)

    def test_identical_low_capacity_only_combines_warnings_on_a_shared_filesystem(self) -> None:
        disk = _DiskUsage(32 * BYTES_PER_GB, 27 * BYTES_PER_GB, 5 * BYTES_PER_GB)
        for shared, labels in ((True, ["shared agent home and root"]), (False, ["agent", "root"])):
            with (
                self.subTest(shared=shared),
                tempfile.TemporaryDirectory() as home,
                patch("lib.agent.cli._read_meminfo", return_value={}),
                patch("lib.agent.cli._read_memory_capacity_bytes", return_value=0),
                patch("lib.agent.cli._agent_storage_inventory", return_value={
                    "size_bytes": {}, "codex_release_count": 0,
                }),
                patch("lib.agent.cli._systemd_properties", return_value={}),
                patch("lib.agent.cli._maintenance_status", return_value={"units": {}, "warnings": [], "errors": []}),
                patch("lib.agent.cli.inspect_agent_maintenance", return_value={"status": "inactive"}),
                patch("lib.agent.cli.shutil.disk_usage", return_value=disk),
                patch("lib.agent.cli._same_filesystem", return_value=shared) as same_filesystem,
            ):
                result = inspect_host_readiness(home)
                same_filesystem.assert_called_once_with(home, "/")
                self.assertEqual(result["warnings"], [f"{label} filesystem has low free-space headroom" for label in labels])
                self.assertEqual(result["disk"]["root_filesystem"]["free_bytes"], disk.free)

    def test_one_query_includes_host_jobs_and_installed_optional_timers(self) -> None:
        def properties(
            unit: str,
            _properties: tuple[str, ...],
            *,
            user: bool = False,
        ) -> dict[str, str]:
            self.assertFalse(user)
            if unit.startswith("auto-update-godot"):
                return {"LoadState": "not-found"}
            if unit == "auto-update-node.timer":
                return {
                    "LoadState": "loaded",
                    "ActiveState": "active",
                    "UnitFileState": "enabled",
                }
            if unit == "auto-update-uv.service":
                return {
                    "LoadState": "loaded",
                    "ActiveState": "failed",
                    "Result": "failed",
                    "ExecMainStatus": "1",
                }
            if unit.endswith(".timer"):
                return {
                    "LoadState": "loaded",
                    "ActiveState": "active",
                    "UnitFileState": "enabled",
                }
            return {
                "LoadState": "loaded",
                "ActiveState": "inactive",
                "Result": "success",
                "ExecMainStatus": "0",
            }

        with self.systemd_query(properties) as query:
            result = _maintenance_status()

        query.assert_called_once()
        self.assertIn("basaltwater-storage", result["units"])
        self.assertIn("basaltwater-maintenance-agent", result["units"])
        self.assertIn("basaltwater-web-panel-audit", result["units"])
        self.assertIn("auto-update-node", result["units"])
        self.assertIn("auto-update-uv", result["units"])
        self.assertNotIn("auto-update-godot", result["units"])
        self.assertIn("auto-update-uv maintenance last failed", result["errors"])

    def test_incomplete_timer_pairs_and_retained_failure_in_partial_output(self) -> None:
        output = """
Id=basaltwater-storage.timer
LoadState=loaded
ActiveState=active
UnitFileState=enabled
Unit=unrelated.service

Id=basaltwater-storage.service
LoadState=not-found
Result=success

Id=basaltwater-maintenance-agent.service
LoadState=loaded
ActiveState=inactive
Result=exit-code
ExecMainExitTimestampMonotonic=123
ExecMainStatus=1

Id=basaltwater-web-panel-audit.timer
LoadState=not-found

Id=basaltwater-web-panel-audit.service
LoadState=not-found
"""
        with patch("lib.agent.cli._run_check", return_value=subprocess.CompletedProcess([], 1, output, "")):
            result = _maintenance_status()
        self.assertNotIn("basaltwater-web-panel-audit", result["units"])
        self.assertIn("basaltwater-storage.service is not loaded", result["warnings"])
        self.assertIn("basaltwater-storage.timer does not report basaltwater-storage.service as its target", result["warnings"])
        self.assertIsNone(result["units"]["basaltwater-storage"]["last_result"])
        self.assertIn("basaltwater-maintenance-agent maintenance last failed", result["errors"])
        self.assertEqual(result["units"]["basaltwater-maintenance-agent"]["last_exit_status"], 1)
        self.assertIsNone(result["units"]["basaltwater-maintenance-agent"]["active"])

    def test_maintenance_requires_observed_exit_for_success(self) -> None:
        for state, systemd_result, exit_at, status, expected_result, expected_status in (
            ("inactive", "success", "0", "0", None, None),
            ("activating", "success", "0", "0", None, None),
            ("inactive", "success", "123", "0", "success", 0),
            ("inactive", "exec-condition", "0", "0", "exec-condition", None),
            ("failed", "resources", "0", "0", "resources", None),
            ("failed", "exit-code", "123", "1", "exit-code", 1),
        ):
            with self.subTest(state=state, result=systemd_result, exit_at=exit_at):
                def properties(unit, requested):
                    if unit.startswith("auto-update-uv."):
                        available = {"LoadState": "not-found"}
                    elif unit.endswith(".timer"):
                        available = {
                            "LoadState": "loaded", "UnitFileState": "enabled", "ActiveState": "active",
                        }
                    else:
                        available = {
                            "LoadState": "loaded", "ActiveState": state, "Result": systemd_result,
                            "ExecMainExitTimestampMonotonic": exit_at, "ExecMainStatus": status,
                        }
                    return {name: available[name] for name in requested if name in available}

                with self.systemd_query(properties):
                    result = _maintenance_status()

                self.assertNotIn("auto-update-uv", result["units"])
                observed = result["units"]["auto-update-apt"]
                self.assertEqual(observed["last_result"], expected_result)
                self.assertEqual(observed["last_exit_status"], expected_status)
                self.assertEqual(bool(result["errors"]), state == "failed")
                self.assertEqual(result["warnings"], [])

    def maintenance(self, service: dict[str, str], saved: dict | None) -> dict:
        def properties(unit, requested):
            if not unit.startswith("cleanup-maintenance."):
                available = {"LoadState": "not-found"}
            elif unit.endswith(".timer"):
                available = {"LoadState": "loaded", "UnitFileState": "enabled", "ActiveState": "active"}
            else:
                available = {"LoadState": "loaded", "ActiveState": "inactive", "Result": "success",
                             "ExecMainExitTimestampMonotonic": "0", "ExecMainStatus": "0", **service}
            return {name: available[name] for name in requested if name in available}

        self.saved_result.side_effect = lambda unit, home: saved if unit == "cleanup-maintenance" else None
        with self.systemd_query(properties):
            result = _maintenance_status()
        return {"unit": result["units"]["cleanup-maintenance"],
                "warnings": [row for row in result["warnings"] if row.startswith("cleanup-maintenance ")],
                "errors": [row for row in result["errors"] if row.startswith("cleanup-maintenance ")]}

    SAVED = {"run_id": "a" * 32, "completed_at": "2026-10-11T03:31:00Z", "result": "success", "exit_status": 0,
             "signal": None, "reclaimed_bytes": 5 * BYTES_PER_MB,
             "deferred": [{"item": "packages", "reason": "maintenance_running"}]}

    def test_saved_maintenance_result_is_used_after_a_reboot(self) -> None:
        unit = self.maintenance({}, self.SAVED)["unit"]
        self.assertEqual({key: unit[key] for key in ("last_result", "last_exit_status", "last_result_source",
                                                     "last_completed", "reclaimed_bytes", "deferred")},
                         {"last_result": "success", "last_exit_status": 0, "last_result_source": "saved",
                          "last_completed": "2026-10-11T03:31:00Z", "reclaimed_bytes": 5 * BYTES_PER_MB,
                          "deferred": self.SAVED["deferred"]})
        failed = self.maintenance({}, {**self.SAVED, "result": "exit-code", "exit_status": 1})
        self.assertEqual(failed["errors"], ["cleanup-maintenance maintenance last failed"])
        self.assertEqual(failed["unit"]["last_exit_status"], 1)
        # A reboot during the job is worth a look, but it is not a failure of the job.
        stopped = self.maintenance({}, {**self.SAVED, "result": "signal", "exit_status": None, "signal": "TERM"})
        self.assertEqual((stopped["errors"], stopped["warnings"]),
                         ([], ["cleanup-maintenance maintenance was stopped before it finished"]))
        killed = self.maintenance({}, {**self.SAVED, "result": "signal", "exit_status": None, "signal": "KILL"})
        self.assertEqual(killed["errors"], ["cleanup-maintenance maintenance last failed"])

    def test_saved_details_need_the_run_that_systemd_reports(self) -> None:
        finished = {"ExecMainExitTimestampMonotonic": "123", "InvocationID": "a" * 32}
        unit = self.maintenance(finished, {**self.SAVED, "result": "exit-code"})["unit"]
        self.assertEqual((unit["last_result"], unit["last_result_source"], unit["last_completed"]),
                         ("success", "systemd", "2026-10-11T03:31:00Z"))
        self.assertEqual(len(unit["deferred"]), 1)
        for saved in ({**self.SAVED, "run_id": "b" * 32}, None):
            unit = self.maintenance(finished, saved)["unit"]
            self.assertEqual((unit["last_result"], unit["last_result_source"], unit["last_completed"],
                              unit["reclaimed_bytes"], unit["deferred"]), ("success", "systemd", None, None, []))

    def test_removed_job_and_missing_record_have_no_result(self) -> None:
        for service, saved in (({"LoadState": "not-found"}, self.SAVED), ({}, None)):
            unit = self.maintenance(service, saved)["unit"]
            self.assertIsNone(unit["last_result"])
            self.assertIsNone(unit["last_result_source"])

    def test_readable_report_lists_results_and_deferrals(self) -> None:
        saved = self.maintenance({}, self.SAVED)["unit"]
        unrecorded = {**saved, "last_completed": None, "reclaimed_bytes": None, "deferred": []}
        with redirect_stdout(StringIO()) as output:
            _print_host_check({"status": "ok", "warnings": [], "errors": [], "maintenance": {
                "cleanup-maintenance": saved, "auto-update-uv": unrecorded,
                "auto-update-node": {**unrecorded, "last_result": None}}})
        self.assertIn("cleanup-maintenance  2026-10-11 03:31:00 UTC, success, freed 5 MiB\n"
                      "          deferred packages: maintenance_running\n", output.getvalue())
        self.assertIn("auto-update-uv  time not recorded, success\n", output.getvalue())
        self.assertNotIn("auto-update-node", output.getvalue())

    def test_maintenance_reports_boot_deadline_alongside_calendar_run(self) -> None:
        def properties(
            unit: str,
            requested: tuple[str, ...],
            *,
            user: bool = False,
        ) -> dict[str, str]:
            self.assertFalse(user)
            if unit.endswith(".timer"):
                available = {
                    "LoadState": "loaded",
                    "ActiveState": "active",
                    "UnitFileState": "enabled",
                    "NextElapseUSecRealtime": "Mon 2026-10-12 00:24:18 CDT",
                    "NextElapseUSecMonotonic": "27min 40.664323s",
                }
            else:
                available = {
                    "LoadState": "loaded",
                    "ActiveState": "inactive",
                    "Result": "success",
                    "ExecMainStatus": "0",
                }
            return {name: available[name] for name in requested if name in available}

        with (
            self.systemd_query(properties),
            patch("lib.systemd_timers.time.monotonic", return_value=1600),
        ):
            result = _maintenance_status()

        self.assertEqual(
            result["units"]["codex-auth-maintenance"]["next_run"],
            "Mon 2026-10-12 00:24:18 CDT or in about 1 minute, whichever is earlier",
        )
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["warnings"], [])

    def test_unavailable_systemd_does_not_report_disabled_or_absent_timers(self) -> None:
        with patch("lib.agent.cli._systemd_properties", return_value={}):
            result = _maintenance_status()

        self.assertEqual(result["errors"], [])
        self.assertIn("auto-update-node", result["units"])
        self.assertIn("auto-update-godot", result["units"])
        self.assertEqual(len(result["warnings"]), len(result["units"]))
        for unit in result["units"].values():
            for name in ("loaded", "enabled", "active", "last_result", "last_exit_status", "next_run"):
                self.assertIsNone(unit[name])
        self.assertTrue(all("could not be inspected" in warning for warning in result["warnings"]))

    def test_partial_systemd_evidence_preserves_observed_failures(self) -> None:
        for unavailable in (".timer", ".service"):
            with self.subTest(unavailable=unavailable):
                def properties(unit: str, _properties: tuple[str, ...]) -> dict[str, str]:
                    if unit.endswith(unavailable):
                        return {}
                    if unit.endswith(".timer"):
                        return {"LoadState": "loaded", "ActiveState": "inactive", "UnitFileState": "disabled"}
                    return {"LoadState": "loaded", "ActiveState": "failed", "Result": "exit-code", "ExecMainStatus": "1"}

                with self.systemd_query(properties):
                    result = _maintenance_status()
                self.assertIn("security-monitor maintenance state could not be inspected; service-manager access may be unavailable", result["warnings"])
                if unavailable == ".timer":
                    self.assertIn("security-monitor maintenance last failed", result["errors"])
                    self.assertIsNone(result["units"]["security-monitor"]["enabled"])
                else:
                    self.assertIn("security-monitor.timer is not enabled and active", result["warnings"])
                    self.assertFalse(result["units"]["security-monitor"]["enabled"])

    def test_read_meminfo_converts_kibibytes_to_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "meminfo")
            with open(path, "w", encoding="utf-8") as file_obj:
                file_obj.write(
                    "MemTotal:       2097152 kB\n"
                    "MemAvailable:    524288 kB\n"
                    "SwapTotal:      1048576 kB\n"
                    "SwapFree:        786432 kB\n"
                )

            values = _read_meminfo(path)

        self.assertEqual(values["MemTotal"], 2 * BYTES_PER_GB)
        self.assertEqual(values["MemAvailable"], 512 * BYTES_PER_MB)
        self.assertEqual(
            values["SwapTotal"] - values["SwapFree"],
            256 * BYTES_PER_MB,
        )

    def test_host_storage_counts_regular_files_once_and_skips_external_trees(self) -> None:
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as outside:
            root = Path(home, "repos")
            root.mkdir()
            (root / "local").write_bytes(b"1234")
            (root / "duplicate").hardlink_to(root / "local")
            (root / "linked").symlink_to(outside)
            (root / "mount").mkdir()
            (root / "mount/other").write_bytes(b"other filesystem")
            Path(outside, "ms-playwright").mkdir()
            Path(outside, "ms-playwright/large").write_bytes(b"x" * 100)
            Path(home, ".cache").symlink_to(outside)
            Path(home, ".codex").symlink_to(outside)
            Path(outside, "packages/standalone/releases/version").mkdir(parents=True)
            with patch("lib.agent.storage_inventory._mounts", return_value={"/": "ext4", str(root / "mount"): "nfs"}):
                storage = inspect_host_storage(home)
            self.assertEqual(storage["size_bytes"]["workspace"], 4)
            self.assertEqual(storage["size_status"]["workspace"], "measured")
            self.assertEqual(storage["size_status"]["browser_cache"], "unavailable")
            self.assertIsNone(storage["size_bytes"]["browser_cache"])
            self.assertIsNone(storage["codex_release_count"])
            self.assertEqual(storage["size_status"]["npm_cache"], "absent")
            self.assertEqual(storage["size_bytes"]["npm_cache"], 0)

    def test_host_storage_shares_entry_and_time_limits_and_reports_lower_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            for name in (".t3/userdata/logs", "repos"):
                root = Path(home, name)
                root.mkdir(parents=True)
                (root / "output").write_bytes(b"data")
            with (
                patch("lib.agent.storage_inventory._mounts", return_value={"/": "ext4"}),
                patch("lib.agent.storage_inventory._HOST_ENTRY_LIMIT", 1),
            ):
                storage = inspect_host_storage(home)
            self.assertEqual(storage["size_bytes"]["t3_logs"], 4)
            self.assertEqual(storage["size_status"]["t3_logs"], "measured")
            self.assertEqual(storage["size_status"]["workspace"], "partial")
            self.assertEqual(storage["scan_limits"], {"workspace": "entries"})
            with (
                patch("lib.agent.storage_inventory._mounts", return_value={"/": "ext4"}),
                patch("lib.agent.storage_inventory.time.monotonic", side_effect=[0, 6, 7]),
            ):
                expired = inspect_host_storage(home)
            self.assertEqual(expired["size_status"]["t3_logs"], "partial")
            self.assertEqual(expired["size_status"]["workspace"], "partial")
            self.assertEqual(expired["scan_limits"], {"t3_logs": "time", "workspace": "time"})

    def test_log_rotations_and_release_count_stay_within_local_storage(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            logs = Path(home, ".t3/userdata/logs")
            logs.mkdir(parents=True)
            (logs / "service.log").write_bytes(b"new")
            (logs / "service.log.1").write_bytes(b"old")
            release = Path(home, ".codex/packages/standalone/releases/version")
            release.mkdir(parents=True)
            with patch("lib.agent.storage_inventory._mounts", return_value={"/": "ext4"}) as mounts:
                storage = inspect_host_storage(home)
                self.assertEqual(storage["codex_release_count"], 1)
                self.assertEqual(storage["size_bytes"]["t3_logs"], 6)
                self.assertEqual(storage["t3_log_metadata"]["current_files"], 1)
                self.assertEqual(storage["t3_log_metadata"]["rotated_files"], 1)
                mounts.return_value[str(release / "bin")] = "nfs"
                self.assertIsNone(inspect_host_storage(home)["codex_release_count"])

    def test_unavailable_storage_never_triggers_codex_retention_or_breaks_readiness(self) -> None:
        with (
            tempfile.TemporaryDirectory() as home,
            patch("lib.agent.storage_inventory._mounts", side_effect=OSError),
            patch("lib.agent.cli._read_meminfo", return_value={}),
            patch("lib.agent.cli._read_memory_capacity_bytes", return_value=0),
            patch("lib.agent.cli._systemd_properties", return_value={}),
            patch("lib.agent.cli._maintenance_status", return_value={"units": {}, "warnings": [], "errors": []}),
            patch("lib.agent.cli.inspect_agent_maintenance", return_value={"status": "inactive"}),
            patch("lib.agent.cli.shutil.disk_usage", return_value=_DiskUsage(32 * BYTES_PER_GB, 8 * BYTES_PER_GB, 24 * BYTES_PER_GB)),
            patch("lib.agent.cli.cleanup_codex_standalone_releases") as retention,
        ):
            result = inspect_host_readiness(home)
        retention.assert_not_called()
        self.assertEqual(result["status"], "warning")
        self.assertIn("browser_cache size could not be inspected", result["warnings"])
        self.assertIsNone(result["agent_storage"]["codex_release_count"])

    def test_memory_capacity_includes_ballooned_sysfs_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            with open(
                os.path.join(temp_dir, "block_size_bytes"),
                "w",
                encoding="utf-8",
            ) as file_obj:
                file_obj.write("8000000\n")
            for index in range(32):
                os.mkdir(os.path.join(temp_dir, f"memory{index}"))

            capacity = _read_memory_capacity_bytes(temp_dir)

        self.assertEqual(capacity, 4 * BYTES_PER_GB)

    def test_ballooned_guest_uses_capacity_for_memory_recommendation(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            meminfo_path = os.path.join(temp_dir, "meminfo")
            memory_path = os.path.join(temp_dir, "memory")
            os.mkdir(memory_path)
            with open(meminfo_path, "w", encoding="utf-8") as file_obj:
                file_obj.write(
                    "MemTotal:       2097152 kB\n"
                    "MemAvailable:   1048576 kB\n"
                )
            with open(
                os.path.join(memory_path, "block_size_bytes"),
                "w",
                encoding="utf-8",
            ) as file_obj:
                file_obj.write("8000000\n")
            for index in range(32):
                os.mkdir(os.path.join(memory_path, f"memory{index}"))

            with (
                patch("lib.agent.cli._agent_storage_inventory") as storage,
                patch("lib.agent.cli._systemd_properties", return_value={}),
                patch("lib.agent.cli.shutil.disk_usage") as disk_usage,
                patch("lib.agent.cli.inspect_agent_maintenance") as maintenance,
            ):
                storage.return_value = {
                    "paths": {},
                    "size_bytes": {},
                    "codex_release_count": 0,
                }
                disk_usage.return_value = _DiskUsage(
                    32 * BYTES_PER_GB,
                    8 * BYTES_PER_GB,
                    24 * BYTES_PER_GB,
                )
                maintenance.return_value = {"status": "inactive"}
                result = inspect_host_readiness(
                    temp_dir,
                    meminfo_path=meminfo_path,
                    memory_sysfs_path=memory_path,
                )

        self.assertEqual(result["memory"]["total_bytes"], 2 * BYTES_PER_GB)
        self.assertEqual(result["memory"]["capacity_bytes"], 4 * BYTES_PER_GB)
        self.assertTrue(result["memory"]["ballooned"])
        self.assertNotIn(
            "memory is below the 4 GiB recommendation for T3 Code with browser or build workloads",
            result["warnings"],
        )

    def test_kernel_reserved_memory_is_not_reported_as_ballooning(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            meminfo_path = os.path.join(temp_dir, "meminfo")
            memory_path = os.path.join(temp_dir, "memory")
            os.mkdir(memory_path)
            with open(meminfo_path, "w", encoding="utf-8") as file_obj:
                file_obj.write(
                    "MemTotal:       4050000 kB\n"
                    "MemAvailable:   3000000 kB\n"
                )
            with open(
                os.path.join(memory_path, "block_size_bytes"),
                "w",
                encoding="utf-8",
            ) as file_obj:
                file_obj.write("8000000\n")
            for index in range(32):
                os.mkdir(os.path.join(memory_path, f"memory{index}"))

            with (
                patch("lib.agent.cli._agent_storage_inventory") as storage,
                patch("lib.agent.cli._systemd_properties", return_value={}),
                patch("lib.agent.cli.shutil.disk_usage") as disk_usage,
                patch("lib.agent.cli.inspect_agent_maintenance") as maintenance,
            ):
                storage.return_value = {
                    "paths": {},
                    "size_bytes": {},
                    "codex_release_count": 0,
                }
                disk_usage.return_value = _DiskUsage(
                    32 * BYTES_PER_GB,
                    8 * BYTES_PER_GB,
                    24 * BYTES_PER_GB,
                )
                maintenance.return_value = {"status": "inactive"}
                result = inspect_host_readiness(
                    temp_dir,
                    meminfo_path=meminfo_path,
                    memory_sysfs_path=memory_path,
                )

        self.assertFalse(result["memory"]["ballooned"])

    def test_host_diagnostic_separates_warnings_from_critical_errors(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            meminfo_path = os.path.join(temp_dir, "meminfo")
            with open(meminfo_path, "w", encoding="utf-8") as file_obj:
                file_obj.write(
                    "MemTotal:       2097152 kB\n"
                    "MemAvailable:    262144 kB\n"
                    "SwapTotal:      1048576 kB\n"
                    "SwapFree:        524288 kB\n"
                )

            storage = {
                "paths": {},
                "size_bytes": {
                    "npm_cache": 3 * BYTES_PER_GB,
                    # Setup's own current and previous browsers can reach this size.
                    "browser_cache": 4 * BYTES_PER_GB,
                    "t3_logs": 0,
                    "codex_packages": 0,
                    "claude_releases": 3 * BYTES_PER_GB,
                    "antigravity_runtime": 3 * BYTES_PER_GB,
                    "workspace": 0,
                },
                "codex_release_count": 3,
                "size_status": {"workspace": "partial"},
                "scan_limits": {"workspace": "time"},
            }
            disk = _DiskUsage(
                32 * BYTES_PER_GB,
                31 * BYTES_PER_GB,
                BYTES_PER_GB,
            )
            with (
                patch(
                    "lib.agent.cli._agent_storage_inventory",
                    return_value=storage,
                ),
                patch("lib.agent.cli._systemd_properties", return_value={"t3code.service": {
                    "MemoryCurrent": str(1800 * BYTES_PER_MB),
                    "MemoryPeak": str(3 * BYTES_PER_GB),
                    "TasksCurrent": "40",
                }}),
                patch("lib.agent.cli._maintenance_status", return_value={"units": {}, "warnings": [], "errors": []}),
                patch("lib.agent.cli.shutil.disk_usage", return_value=disk),
                patch("lib.agent.cli._same_filesystem", return_value=True),
                patch("lib.agent.cli.cleanup_codex_standalone_releases",
                      return_value=CodexCleanupResult(selected=('unused',))),
                patch("lib.agent.cli.os.path.exists", return_value=False),
            ):
                result = inspect_host_readiness(
                    temp_dir,
                    meminfo_path=meminfo_path,
                    memory_sysfs_path=os.path.join(temp_dir, "missing-memory"),
                )

        self.assertFalse(result["healthy"])
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["errors"], ["shared agent home and root filesystem has critical free-space pressure"])
        self.assertIn("workspace size is a lower bound because the host scan reached its time limit", result["warnings"])
        self.assertIn(
            "memory is below the 4 GiB recommendation for T3 Code with browser or build workloads",
            result["warnings"],
        )
        self.assertIn(
            "npm_cache exceeds its diagnostic size threshold",
            result["warnings"],
        )
        self.assertNotIn(
            "browser_cache exceeds its diagnostic size threshold",
            result["warnings"],
        )
        self.assertIn(
            "claude_releases exceeds its diagnostic size threshold",
            result["warnings"],
        )
        self.assertIn(
            "antigravity_runtime exceeds its diagnostic size threshold",
            result["warnings"],
        )
        self.assertIn(
            "unused Codex standalone releases exceed retention policy",
            result["warnings"],
        )


if __name__ == "__main__":
    unittest.main()
