"""Service collection and navigation regressions for the dashboard."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from common.service_tools import web_panel_service as panel
from common.service_tools import web_panel_diagnostics as diagnostics
from common.service_tools import web_panel_jobs as jobs
from common.service_tools.web_panel_features import PanelFeatures


class DashboardTest(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(panel, "collect_filesystems", return_value=[]))
        self.enterContext(patch.object(panel, "collect_pressure", return_value=[]))
        self.enterContext(patch.object(panel.WebPanelState, "features", return_value=PanelFeatures()))
        # Agent activity has its own temporary-state integration tests. Other
        # dashboard checks must not read the developer account's private tasks.
        snapshot = patch.object(panel.AgentTasks, "snapshot", return_value={"tasks": [], "runs": []})
        snapshot.start()
        self.addCleanup(snapshot.stop)

    def test_non_codex_panel_startup_leaves_task_storage_uninspected_and_absent(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            state = panel.WebPanelState({"features": {}}, agent_home=home)
            for features in (PanelFeatures(), PanelFeatures(tools=frozenset({"git"})),
                             PanelFeatures(tools=frozenset({"claude", "opencode"}), t3=True)):
                with self.subTest(features=features), patch.object(state, "features", return_value=features), patch.object(
                    panel, "worker_status",
                ) as worker, patch.object(state.agent_tasks, "start") as start:
                    state.start_background_workers()
                worker.assert_not_called()
                start.assert_not_called()
                self.assertEqual(list(Path(home).iterdir()), [])

    def test_codex_panel_falls_back_only_without_an_independent_worker(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            state = panel.WebPanelState({"features": {}}, agent_home=home)
            for installed, running in ((False, False), (True, False), (False, True), (True, True)):
                with self.subTest(installed=installed, running=running), patch.object(
                    state, "features", return_value=PanelFeatures(tools=frozenset({"codex"})),
                ), patch.object(panel, "worker_status", return_value={"installed": installed, "running": running}) as worker, patch.object(
                    state.agent_tasks, "start",
                ) as start:
                    state.start_background_workers()
                worker.assert_called_once_with(state.agent_tasks)
                start.assert_called_once_with(scheduler=not (installed or running))

    def test_publishing_poll_does_not_require_codex_or_inspect_its_lease(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            state = panel.WebPanelState({"features": {}}, agent_home=home)
            for provider in ("butler", "steamcmd"):
                with self.subTest(provider=provider), patch.object(
                    state, "features", return_value=PanelFeatures(tools=frozenset({provider})),
                ), patch.object(panel, "worker_status") as worker, patch.object(state.agent_tasks, "start") as start:
                    state.start_background_workers()
                worker.assert_not_called()
                start.assert_called_once_with(scheduler=False)

    def test_host_snapshot_reports_load_swap_inodes_and_kernel(self) -> None:
        def proc_file(path: str, **_kwargs: object) -> StringIO:
            if path == "/proc/uptime":
                return StringIO("3600 100\n")
            if path == "/proc/meminfo":
                return StringIO("MemTotal: 8000 kB\nMemAvailable: 2000 kB\nSwapTotal: 4000 kB\nSwapFree: 3000 kB\n")
            raise AssertionError(f"Unexpected file read: {path}")

        with (
            patch("builtins.open", side_effect=proc_file),
            patch.object(panel.os, "getloadavg", return_value=(6.0, 4.0, 2.0)),
            patch.object(panel.os, "cpu_count", return_value=4),
            patch.object(panel.os, "statvfs", return_value=SimpleNamespace(f_files=1000, f_ffree=99)),
            patch.object(panel.os, "uname", return_value=SimpleNamespace(release="test-kernel", machine="x86_64")),
            patch.object(panel.shutil, "disk_usage", return_value=SimpleNamespace(total=100, used=75, free=19)),
            patch.object(panel, "_timer_properties", return_value={"LoadState": "loaded", "ActiveState": "inactive"}),
            patch.object(panel.os.path, "exists", return_value=True),
        ):
            records = {record["label"]: record for record in panel.collect_system_overview()}
        self.assertEqual(len(records), 8)
        self.assertEqual(records["Load average (1m)"]["value"], "6.00")
        self.assertEqual(records["Load average (1m)"]["status"], "warning")
        self.assertEqual(records["Load average (1m)"]["description"], "5m 4.00 · 15m 2.00 · 4 logical CPUs")
        self.assertEqual(records["Memory"]["value"], "75% used")
        self.assertEqual(records["Swap"]["value"], "25% used")
        self.assertEqual(records["Root disk"]["value"], "80% used")
        self.assertEqual(records["Root disk"]["description"], "19 B available of 100 B")
        self.assertEqual(records["Root inodes"]["value"], "91% used")
        self.assertEqual(records["Root inodes"]["description"], "99 free of 1,000")
        self.assertEqual(records["Kernel"]["value"], "test-kernel")
        self.assertEqual(records["Kernel"]["description"], "x86_64")
        self.assertEqual(records["Maintenance"]["value"], "Reboot required")
        self.assertEqual(records["Maintenance"]["status"], "warning")
        self.assertIn("timer needs attention", records["Maintenance"]["description"])

    def test_missing_host_readings_and_zero_capacity_remain_explicit(self) -> None:
        cases = (
            ({}, "Unavailable", SimpleNamespace(f_files=0, f_ffree=0), "Not reported"),
            ({"MemTotal": 8000, "SwapTotal": 0, "SwapFree": 0}, "Not configured", OSError("No filesystem"), "Unavailable"),
        )
        for memory, swap, filesystem, inodes in cases:
            with (
                self.subTest(memory=memory),
                patch("builtins.open", side_effect=OSError("No proc")),
                patch.object(panel, "_read_proc_values", return_value=memory),
                patch.object(panel.os, "getloadavg", side_effect=OSError("No load")),
                patch.object(panel.os, "cpu_count", return_value=None),
                patch.object(panel.os, "statvfs", side_effect=filesystem if isinstance(filesystem, OSError) else None, return_value=filesystem),
                patch.object(panel.os, "uname", side_effect=OSError("No kernel")),
                patch.object(panel.shutil, "disk_usage", side_effect=OSError("No disk") if memory else None,
                             return_value=SimpleNamespace(total=0, used=0, free=0)),
                patch.object(panel, "_timer_properties", return_value={}),
                patch.object(panel.os.path, "exists", return_value=False),
            ):
                records = {record["label"]: record for record in panel.collect_system_overview()}
            for label in ("Uptime", "Load average (1m)", "Memory", "Root disk", "Kernel"):
                self.assertEqual(records[label]["value"], "Unavailable")
            self.assertEqual(records["Swap"]["value"], swap)
            self.assertEqual(records["Root inodes"]["value"], inodes)

    def test_missing_gateway_readiness_is_not_reported_as_responding(self) -> None:
        with (
            patch.object(panel.shutil, "which", return_value="/test/basaltwater-web"),
            patch.object(panel, "_internal_web_landing_service", return_value=None),
            patch.object(panel, "_run_json", side_effect=[{"forwards": [
                {"name": "unknown", "url": "https://example.test/"},
                {"name": "up", "url": "https://example.test:8444/", "ready": True},
                {"name": "down", "url": "https://example.test:8445/", "ready": False},
            ]}, {}]),
        ):
            services = panel.discover_basaltwater_web_services()
        self.assertEqual([record["description"] for record in services], ["Readiness not reported", "live", "not responding"])

    def test_rendered_views_share_sidebar_without_collecting_on_demand_data(self) -> None:
        state = panel.WebPanelState({
            "host": "example.test", "username": "agent", "system_type": "server_dev",
            "features": {}, "services": [], "access": [],
        })
        with (
            patch.object(panel, "discover_basaltwater_web_services", return_value=[]),
            patch.object(panel, "discover_certificate_trust", return_value=None),
            patch.object(panel, "collect_system_overview", return_value=[]),
            patch.object(state, "audit_snapshot", return_value={"status": "ok", "events": []}),
            patch.object(state, "service_health") as service_health,
            patch.object(jobs, "collect_jobs") as collect_jobs,
            patch.object(diagnostics, "collect_diagnostics") as collect_diagnostics,
        ):
            pages = [
                panel.render_page(state), panel.render_service_status(state, False),
                jobs.render_jobs(False, panel._PAGE_STYLE, "example.test", navigation=state.navigation("jobs")),
                diagnostics.render_diagnostics(diagnostics.DiagnosticQuery(), panel._PAGE_STYLE, "example.test", navigation=state.navigation("logs")),
            ]
        service_health.assert_not_called()
        collect_jobs.assert_not_called()
        collect_diagnostics.assert_not_called()
        sidebars = [page.split('<nav class="sidebar"', 1)[1].split('</nav>', 1)[0] for page in pages]
        for sidebar in sidebars:
            self.assertEqual(sidebar.count('aria-current="page"'), 2)
            desktop = sidebar.split('<div class="nav-links nav-desktop">', 1)[1].split('</div>', 1)[0]
            expected = sidebars[0].split('<div class="nav-links nav-desktop">', 1)[1].split('</div>', 1)[0]
            self.assertEqual(desktop.replace(' aria-current="page"', ''), expected.replace(' aria-current="page"', ''))
            self.assertNotIn("One machine", sidebar)
            self.assertNotIn("whole workspace", sidebar)

    def test_service_summary_uses_existing_results_and_counts_each_service_once(self) -> None:
        state = panel.WebPanelState({
            "host": "example.test", "username": "agent", "system_type": "server_dev",
            "features": {}, "access": [], "services": [
                {"label": "Editor", "url": "https://example.test:8444/", "description": "live"},
                {"label": "Review", "url": "https://example.test:8445/", "description": "not responding"},
                {"label": "Library", "url": "https://example.test:8446/", "description": "Readiness not reported"},
                {"label": "HomeBox", "url": "https://example.test:8447/", "description": "live",
                 "probe": {"kind": "homebox", "port": 8447}},
            ],
        })
        with (
            patch.object(panel, "discover_basaltwater_web_services", return_value=[]),
            patch.object(panel, "discover_certificate_trust", return_value=None),
            patch.object(panel, "_probe_homebox", return_value=("attention", "Registration is open")) as probe,
            patch.object(panel, "collect_system_overview", return_value=[]),
            patch.object(state, "audit_snapshot", return_value={"status": "ok", "events": []}),
        ):
            page = panel.render_page(state)
        probe.assert_called_once_with(8447)
        self.assertIn("4 services · 1 responding · 2 need attention · 1 not checked", page)
        self.assertIn("Registration is open", page)

    def test_usage_meters_are_bounded_and_service_states_keep_text_labels(self) -> None:
        state = panel.WebPanelState({
            "host": "example.test", "username": "agent", "system_type": "server_dev",
            "features": {}, "access": [], "services": [
                {"label": "HTTPS service: editor <team>", "url": "https://example.test:8444/", "description": "live"},
                {"label": "HTTPS service: review", "url": "https://example.test:8445/", "description": "not responding"},
            ],
        })
        for value, meters in (
            ("85% used", 1), ("Unavailable", 0), ("101% used", 0),
            ('<script>% used', 0), ("²% used", 0), ("9" * 5000 + "% used", 0),
        ):
            state.status_cache = panel.status_model.StatusCache()
            with (
                self.subTest(value=value),
                patch.object(panel, "discover_basaltwater_web_services", return_value=[]),
                patch.object(panel, "discover_certificate_trust", return_value=None),
                patch.object(panel, "collect_system_overview", return_value=[{"label": "Memory", "value": value, "description": "Example data"}]),
                patch.object(state, "audit_snapshot", return_value={"status": "ok", "events": []}),
            ):
                page = panel.render_page(state)
                self.assertEqual(page.count('<meter '), meters)
                self.assertIn('class="card-status ready">Responding', page)
                self.assertIn('class="card-status unavailable">Not responding', page)
                self.assertIn('editor &lt;team&gt;', page)
                self.assertNotIn('<script>', page)
                if meters:
                    self.assertIn('value="85" aria-label="Memory used"', page)
                    self.assertIn('class="metric-value warning"', page)

    def test_partial_systemctl_failure_preserves_installed_units(self) -> None:
        output = (
            "Id=nginx.service\nLoadState=loaded\nActiveState=active\nSubState=running\n\n"
            "Id=homebox.service\nLoadState=loaded\nActiveState=failed\nSubState=failed\n\n"
            "Id=gogs.service\nLoadState=not-found\nActiveState=inactive\n\n"
            "Id=unrelated.service\nLoadState=loaded\nActiveState=active\n"
        )
        with patch.object(panel.subprocess, "run", side_effect=[
            SimpleNamespace(returncode=1, stdout=output),
            OSError("No user bus"),
        ]) as run:
            records = panel.collect_service_health(user_services=True)
        self.assertEqual([r["value"] for r in records], ["active", "failed", "Unavailable"])
        self.assertEqual([r["label"] for r in records], ["Web gateway", "HomeBox", "User services"])
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args.kwargs["timeout"], 2)
        self.assertIn("--user", run.call_args.args[0])

    def test_proxmox_host_services_use_installed_system_unit_health(self) -> None:
        installed = {
            "pveproxy.service": "active", "pvedaemon.service": "failed",
            "pvestatd.service": "active", "pve-cluster.service": "active",
            "pve-firewall.service": "inactive",
        }
        absent = {"proxmox-firewall.service", "corosync.service"}
        output = "\n\n".join(
            f"Id={unit}\nLoadState=loaded\nActiveState={status}\nSubState={status}"
            for unit, status in installed.items()
        ) + "\n\n" + "\n\n".join(
            f"Id={unit}\nLoadState=not-found\nActiveState=inactive" for unit in sorted(absent)
        )
        with patch.object(panel.subprocess, "run", return_value=SimpleNamespace(returncode=1, stdout=output)) as run:
            records = panel.collect_service_health(user_services=False)
        self.assertEqual({record["unit"]: record["value"] for record in records}, installed)
        run.assert_called_once()
        command = run.call_args.args[0]
        self.assertEqual(command[:2], ["systemctl", "show"])
        self.assertTrue((set(installed) | absent).issubset(command))
        self.assertNotIn("--user", command)

    def test_proxmox_dashboard_uses_friendly_profile_name(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            state = panel.WebPanelState({
                "host": "pve.example.test", "username": "root", "system_type": "server_proxmox",
                "features": {}, "services": [], "access": [],
            }, agent_home=home)
            with (
                patch.object(panel, "discover_basaltwater_web_services", return_value=[]),
                patch.object(panel, "discover_certificate_trust", return_value=None),
                patch.object(panel, "collect_system_overview", return_value=[]),
                patch.object(state, "audit_snapshot", return_value={"status": "ok", "events": []}),
            ):
                page = panel.render_page(state)
            self.assertIn("Proxmox", page)
            self.assertNotIn("Server Proxmox", page)
            self.assertEqual(list(Path(home).iterdir()), [])

    def test_timeouts_and_empty_output_are_not_healthy(self) -> None:
        with patch.object(panel.subprocess, "run", side_effect=[
            subprocess.TimeoutExpired("systemctl", 2),
            SimpleNamespace(returncode=1, stdout=""),
        ]):
            records = panel.collect_service_health(user_services=True)
        self.assertEqual([r["value"] for r in records], ["Unavailable", "Unavailable"])

    def test_machine_without_t3_does_not_query_a_user_service_manager(self) -> None:
        with patch.object(panel.subprocess, "run", return_value=SimpleNamespace(returncode=1, stdout="")) as run:
            records = panel.collect_service_health(user_services=False)
        self.assertEqual([row["label"] for row in records], ["System services"])
        run.assert_called_once()
        self.assertNotIn("--user", run.call_args.args[0])

    def test_empty_service_result_is_cached_and_expires(self) -> None:
        state = panel.WebPanelState({"features": {}})
        with (
            patch.object(panel, "collect_service_health", return_value=[]) as collect,
            patch("common.service_tools.web_panel_status.time.monotonic", side_effect=[0, 0, 1, 31, 31]),
        ):
            for _ in range(3):
                self.assertEqual(state.service_health().value, [])
        self.assertEqual(collect.call_count, 2)

    def test_navigation_and_history_preserve_escaped_content(self) -> None:
        state = panel.WebPanelState({
            "title": "Example <server>", "host": "example.test", "username": "agent",
            "system_type": "server_dev", "features": {}, "services": [], "access": [],
        })
        events = [{"meaning": f"Event <{i}>", "severity": "warning"} for i in range(8)]
        with (
            patch.object(panel, "discover_basaltwater_web_services", return_value=[]),
            patch.object(panel, "discover_certificate_trust", return_value=None),
            patch.object(panel, "collect_system_overview", return_value=[]),
            patch.object(state, "audit_snapshot", return_value={"events": events, "status": "ok"}),
        ):
            page = panel.render_page(state)
        self.assertIn('aria-label="Panel sections"', page)
        self.assertNotIn('href="/#', page)
        self.assertNotIn('href="#maintenance-heading"', page)
        self.assertIn('id="maintenance-heading"', page)
        for anchor in ("notifications-heading", "trust", "agent-activity-heading", "services-heading", "access-heading"):
            self.assertNotIn(f'id="{anchor}"', page)
            self.assertNotIn(f'href="#{anchor}"', page)
        self.assertIn("Show 3 more events", page)
        self.assertIn("8 warning/error events", page)
        self.assertIn('href="#audit-heading">Review 8 audit events', page)
        self.assertIn("Event &lt;7&gt;", page)
        self.assertNotIn("Event <7>", page)
        self.assertIn('href="/services"', page)
        self.assertNotIn("homebox.service · failed", page)
        self.assertLess(page.index('id="overview-heading"'), page.index('id="audit-heading"'))

    def test_dashboard_does_not_probe_local_services(self) -> None:
        state = panel.WebPanelState({
            "title": "Example", "host": "example.test", "username": "agent",
            "system_type": "server_dev", "features": {}, "services": [], "access": [],
        })
        with (
            patch.object(panel, "discover_basaltwater_web_services", return_value=[]),
            patch.object(panel, "discover_certificate_trust", return_value=None),
            patch.object(state, "service_health") as service_health,
        ):
            panel.render_page(state)
        service_health.assert_not_called()

    def test_service_status_requires_explicit_load(self) -> None:
        state = panel.WebPanelState({"host": "example.test", "features": {}})
        health = [{
            "label": "HomeBox", "value": "failed",
            "description": "homebox.service · failed", "unit": "homebox.service",
        }]
        with patch.object(panel, "collect_service_health", return_value=health) as collect:
            unloaded = panel.render_service_status(state, False)
        collect.assert_not_called()
        self.assertIn("no automatic refresh", unloaded)
        with patch.object(panel, "collect_service_health", return_value=health) as collect:
            loaded = panel.render_service_status(state, True)
        collect.assert_called_once()
        self.assertIn("1 record · 1 failed", loaded)
        self.assertNotIn("Hide active services", loaded)
        self.assertIn('/logs?service=homebox.service', loaded)
        self.assertIn('id="service-homebox.service"', loaded)
        self.assertIn('homebox.service&amp;window=24h&amp;priority=3&amp;load=1#diagnostic-results', loaded)

    def test_failed_services_come_first_without_reordering_the_cached_snapshot(self) -> None:
        state = panel.WebPanelState({"host": "example.test", "features": {}})
        records = [{"label": label, "value": value, "description": "Test"}
                   for label, value in (("One", "active"), ("Two", "Unavailable"), ("Three", "failed"), ("Four", "inactive"))]
        with patch.object(state, "service_health", return_value=panel.status_model.Reading(records, 123)):
            loaded = panel.render_service_status(state, True)
        self.assertIn("4 records · 1 failed · 1 unavailable · 1 inactive or changing state", loaded)
        self.assertIn("Hide active services", loaded)
        self.assertLess(loaded.index("<dt>Three"), loaded.index("<dt>Two"))
        self.assertLess(loaded.index("<dt>Two"), loaded.index("<dt>One"))
        self.assertEqual(records[0]["value"], "active")

    def test_unavailable_service_read_does_not_claim_no_services_are_installed(self) -> None:
        state = panel.WebPanelState({"host": "example.test", "features": {}})
        with patch.object(state, "service_health", return_value=panel.status_model.Reading(None, None, True)):
            page = panel.render_service_status(state, True)
        self.assertIn("Service status could not be loaded", page)
        self.assertNotIn("0 records", page)
        self.assertNotIn("No supported local services were found", page)

    def test_service_status_route_rejects_bad_query_without_probe(self) -> None:
        handler = object.__new__(panel.WebPanelHandler)
        handler.path = "/services?load=1&load=1"
        handler._send = Mock()
        with patch.object(panel, "render_service_status") as render:
            handler.do_GET()
        render.assert_not_called()
        self.assertEqual(handler._send.call_args.args[0].value, 400)

    def test_audit_export_suppresses_maintenance_and_routine_modules_and_renders_summary(self) -> None:
        from datetime import datetime, timedelta, timezone
        from common.service_tools.web_panel_audit_export import collect_audit_snapshot

        now = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
        local_now = now.astimezone().replace(tzinfo=None)
        maint_window = (local_now - timedelta(minutes=20), local_now - timedelta(minutes=10))
        in_window = (local_now - timedelta(minutes=15)).strftime("%m/%d/%y %H:%M:%S")
        outside = (local_now - timedelta(minutes=5)).strftime("%m/%d/%y %H:%M:%S")

        def run_audit(command: list[str], **kwargs: object) -> SimpleNamespace:
            if command == ["/usr/sbin/auditctl", "-s"]:
                kwargs["stdout"].write(b"enabled 1\npid 123\n")
                return SimpleNamespace(returncode=0)
            if command == ["/usr/sbin/auditctl", "-l"]:
                rules = "\n".join(f"-w /example/{k} -p wa -k {k}" for k in (
                    "identity", "sudoers", "sshd_config", "modules", "privileged",
                ))
                kwargs["stdout"].write(rules.encode("utf-8"))
                return SimpleNamespace(returncode=0)
            if "sudoers" in command:
                kwargs["stdout"].write((
                    f"----\ntype=PATH msg=audit({in_window}.100:1): name=\"/etc/sudoers.d/README.dpkg-new\"\n"
                    f"type=SYSCALL msg=audit({in_window}.100:1): syscall=openat auid=unset uid=root exe=\"/usr/bin/dpkg\"\n"
                    f"----\ntype=PATH msg=audit({in_window}.200:2): name=\"(null)\"\n"
                    f"type=PATH msg=audit({in_window}.200:2): name=\"/etc/sudoers\"\n"
                    f"type=SYSCALL msg=audit({in_window}.200:2): syscall=openat auid=1000 uid=root exe=\"/usr/bin/visudo\"\n"
                ).encode("utf-8"))
                return SimpleNamespace(returncode=0)
            if "modules" in command:
                kwargs["stdout"].write((
                    f"----\ntype=KERN_MODULE msg=audit({outside}.100:3): name=\"nft_limit\"\n"
                    f"type=SYSCALL msg=audit({outside}.100:3): syscall=finit_module success=yes auid=unset uid=root exe=\"/usr/bin/kmod\"\n"
                    f"----\ntype=KERN_MODULE msg=audit({outside}.200:4): name=\"custom_lkm\"\n"
                    f"type=SYSCALL msg=audit({outside}.200:4): syscall=init_module success=yes auid=1000 uid=root exe=\"/usr/sbin/insmod\"\n"
                ).encode("utf-8"))
                return SimpleNamespace(returncode=0)
            kwargs["stderr"].write(b"<no matches>\n")
            return SimpleNamespace(returncode=1)

        with (
            patch("common.service_tools.web_panel_audit_export._audit_applicable", return_value=True),
            patch("common.service_tools.web_panel_audit_export.shutil.which", side_effect=lambda name, **_: f"/usr/sbin/{name}"),
            patch("common.service_tools.web_panel_audit_export.subprocess.run", side_effect=run_audit),
            patch("common.service_tools.web_panel_audit_export.managed_setup_audit_windows", return_value=[]),
            patch("common.service_tools.web_panel_audit_export.managed_maintenance_audit_windows", return_value=[maint_window]),
        ):
            snapshot = collect_audit_snapshot(now=now)

        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["suppressed_maintenance_events"], 1)
        self.assertEqual(snapshot["suppressed_routine_module_events"], 1)
        self.assertEqual(len(snapshot["events"]), 2)
        by_key = {event["key"]: event for event in snapshot["events"]}
        self.assertEqual(by_key["sudoers"]["paths"], ["/etc/sudoers"])
        self.assertEqual(by_key["modules"]["module_names"], ["custom_lkm"])
        self.assertEqual(by_key["modules"]["outcomes"], ["succeeded"])

        state = panel.WebPanelState({
            "title": "Example", "host": "example.test", "username": "agent",
            "system_type": "server_dev", "features": {}, "services": [], "access": [],
        })
        with (
            patch.object(panel, "discover_basaltwater_web_services", return_value=[]),
            patch.object(panel, "discover_certificate_trust", return_value=None),
            patch.object(panel, "collect_system_overview", return_value=[]),
            patch.object(state, "audit_snapshot", return_value=snapshot),
        ):
            page = panel.render_page(state)
        self.assertIn("Omitted 2 routine audit events (1 during managed package maintenance, 1 routine kernel module autoload).", page)
        self.assertIn("<dt>Modules</dt><dd>custom_lkm</dd>", page)
        self.assertNotIn("(null)", page)

    def test_notification_history_drawer_does_not_nest_show_more_details(self) -> None:
        records = [
            {
                "received_at": f"2026-10-04T12:{index:02d}:00+00:00",
                "source_ip": f"192.0.2.{index + 10}",
                "notification": {
                    "schema_version": 2,
                    "event": {
                        "id": f"{index:032x}",
                        "type": "backup",
                        "state": "success",
                        "status": "good",
                        "deduplication_key": f"backup:host-{index}",
                    },
                    "operator": {
                        "subject": f"Backup ok {index}",
                        "job": "backup",
                        "system": f"host-{index}",
                        "what_happened": "Completed cleanly.",
                        "suggested_actions": [],
                        "details": "",
                    },
                    "data": {},
                },
            }
            for index in range(8)
        ]
        state = Mock()
        state.notification_ingest_enabled.return_value = True
        state.notification_events.return_value = records
        state.notification_acknowledgments.return_value = {}
        state.notification_ingest_url.return_value = None
        state.csrf_token = "csrf-token"
        section, unresolved = panel._render_notification_section(state)
        self.assertEqual(unresolved, 0)
        self.assertIn("Notification history (8 received)", section)
        self.assertIn("Sender health and last contact (8 machines)", section)
        self.assertNotIn("Show 3 more", section)

    def test_overflow_unresolved_alerts_label_count_and_exact_bulk_targets(self) -> None:
        records = [
            {
                "received_at": f"2026-10-04T12:{index:02d}:00+00:00",
                "source_ip": f"192.0.2.{index + 10}",
                "notification": {
                    "schema_version": 2,
                    "event": {
                        "id": f"{index:032x}",
                        "type": "security.activity",
                        "state": "firing",
                        "status": "warning",
                        "deduplication_key": f"security_monitor:activity:host-{index}",
                    },
                    "operator": {
                        "subject": f"Warning {index}",
                        "job": "security_monitor",
                        "system": f"host-{index}",
                        "what_happened": "Check warning.",
                        "suggested_actions": [],
                        "details": "",
                    },
                    "data": {},
                },
            }
            for index in range(6)
        ]
        state = Mock()
        state.notification_ingest_enabled.return_value = True
        state.notification_events.return_value = records
        state.notification_acknowledgments.return_value = {}
        state.notification_ingest_url.return_value = None
        state.csrf_token = "csrf-token"
        section, unresolved = panel._render_notification_section(state)
        self.assertEqual(unresolved, 6)
        self.assertIn("Mark all 6 reviewed", section)
        self.assertIn('name="items"', section)
        self.assertNotIn('name="before"', section)
        self.assertIn("Show 1 more unresolved alert", section)
        self.assertNotIn("Show 1 more unresolved alerts", section)


if __name__ == "__main__":
    unittest.main()
