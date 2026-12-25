"""Integration regressions for audit applicability and certificate wiring."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from common import web_panel_events
from common.service_tools import web_panel_audit_export as exporter
from common.service_tools import web_panel_service as panel
from common.service_tools.web_panel_status import Reading, audit_summary
from lib.machine_state import can_manage_auditd, machine_type_context


class PanelBugfixTests(unittest.TestCase):
    def test_audit_applicability_ignores_missing_or_stale_snapshots_only_when_expected(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'audit.json'
            for machine in ('unprivileged', 'privileged', 'oci', 'wsl', 'vm', 'hardware'):
                with self.subTest(machine=machine), machine_type_context(machine), patch('lib.machine_state.detect_machine_type', return_value=machine):
                    applicable = machine in ('vm', 'hardware')
                    self.assertEqual(can_manage_auditd(), applicable)
                    for content in (None, json.dumps({'version': 1, 'status': 'ok',
                            'generated_at': '2000-01-01T00:00:00+00:00', 'events': []})):
                        if content:
                            path.write_text(content)
                        elif path.exists():
                            path.unlink()
                        snapshot = web_panel_events.load_audit_snapshot(str(path))
                        if applicable:
                            self.assertIn(snapshot['status'], ('unavailable', 'degraded'))
                            self.assertTrue(snapshot['issues'])
                        else:
                            self.assertEqual(snapshot['status'], 'not_applicable')
                            self.assertEqual(snapshot['issues'], [])
                            reading = Reading(snapshot, None)
                            rendered = panel._render_audit_section(reading, audit_summary(reading), {})
                            self.assertNotIn('data-panel-resource="audit"', rendered)
                            self.assertNotIn('0 events', rendered)
                            self.assertIn('Not applicable', rendered)
                            self.assertNotIn('needs attention', rendered)
                            self.assertNotIn('No matching audit events were recorded', rendered)

    def test_exporter_skips_tools_only_for_inapplicable_machines(self):
        for machine in ('unprivileged', 'vm'):
            with self.subTest(machine=machine), machine_type_context(machine), patch.object(exporter, '_audit_tool', return_value=None) as tool:
                snapshot = exporter.collect_audit_snapshot()
                self.assertEqual(snapshot['status'], 'unavailable' if machine == 'vm' else 'not_applicable')
                self.assertEqual(tool.call_count, int(machine == 'vm'))

    def test_exporter_marks_partial_query_output_degraded_and_retains_events(self):
        def query(command, **_kwargs):
            if "sudoers" in command:
                return (
                    0,
                    '----\ntype=PATH msg=audit(1766400000.100:1): name="/etc/sudoers"\n',
                    "Could not read a rotated audit log\n",
                )
            return 1, "", "<no matches>\n"

        with (
            patch.object(exporter, "_audit_applicable", return_value=True),
            patch.object(exporter, "_audit_tool", return_value="/usr/sbin/ausearch"),
            patch.object(exporter, "_audit_health", return_value=("ok", [])),
            patch.object(exporter, "_run_bounded_with_stderr", side_effect=query),
            patch.object(exporter, "managed_setup_audit_windows", return_value=[]),
            patch.object(exporter, "managed_maintenance_audit_windows", return_value=[]),
        ):
            snapshot = exporter.collect_audit_snapshot()

        self.assertEqual(snapshot["status"], "degraded")
        self.assertEqual([event["paths"] for event in snapshot["events"]], [["/etc/sudoers"]])
        self.assertEqual(len(snapshot["issues"]), 1)
        self.assertIn("Administrator access policy changed", snapshot["issues"][0])
        self.assertNotIn("rotated audit log", snapshot["issues"][0])

    def test_non_audit_profiles_and_exporter_policy_skip_audit_coverage_warnings(self):
        from common.web_panel_steps import _configure_audit_exporter, build_web_panel_manifest
        from lib.config import SetupConfig
        from tests.unit_fakes import FakeSystemd

        with patch.dict(exporter.os.environ, {'BASALTWATER_AUDIT_APPLICABLE': '0'}), \
             patch.object(exporter, '_audit_tool', return_value=None) as tool:
            snapshot = exporter.collect_audit_snapshot()
        self.assertEqual(snapshot['status'], 'not_applicable')
        self.assertEqual(snapshot['issues'], [])
        tool.assert_not_called()

        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'audit.json'
            for system_type in ('server_proxmox', 'server_github_runner'):
                with self.subTest(system_type=system_type), patch('lib.machine_state.detect_machine_type', return_value='vm'):
                    snapshot = web_panel_events.load_audit_snapshot(str(path), system_type=system_type)
                    self.assertEqual(snapshot['status'], 'not_applicable')
                    self.assertEqual(snapshot['issues'], [])
                    manifest = build_web_panel_manifest(
                        SetupConfig(
                            host='node.example.test',
                            username='root' if system_type == 'server_proxmox' else 'admin',
                            system_type=system_type,
                            machine_type='vm',
                            web_panel_port=9443,
                            **({'ci_repository': 'owner/repo', 'ci_allowed_users': ['octocat']} if system_type == 'server_github_runner' else {}),
                        ),
                        ['node.example.test'],
                    )
                    self.assertFalse(manifest['features']['audit'])
                    state = panel.WebPanelState(manifest, audit_snapshot_path=str(path), agent_home=temporary)
                    self.assertEqual(state.audit_snapshot()['status'], 'not_applicable')

            with patch('lib.machine_state.detect_machine_type', return_value='vm'):
                privileged_manifest = build_web_panel_manifest(
                    SetupConfig(host='node.example.test', username='admin', system_type='server_lite',
                                machine_type='privileged', web_panel_port=9443),
                    ['node.example.test'],
                )
                self.assertFalse(privileged_manifest['features']['audit'])
                state = panel.WebPanelState(privileged_manifest, audit_snapshot_path=str(path), agent_home=temporary)
                self.assertEqual(state.audit_snapshot()['status'], 'not_applicable')

                vm_manifest = build_web_panel_manifest(
                    SetupConfig(host='node.example.test', username='admin', system_type='server_lite',
                                machine_type='vm', web_panel_port=9443),
                    ['node.example.test'],
                )
                self.assertTrue(vm_manifest['features']['audit'])

            service_file = Path(temporary) / 'audit.service'
            timer_file = Path(temporary) / 'audit.timer'
            with patch.multiple(
                'common.web_panel_steps',
                WEB_PANEL_AUDIT_SERVICE_FILE=str(service_file),
                WEB_PANEL_AUDIT_TIMER_FILE=str(timer_file),
            ), patch('lib.unit_transaction.run', side_effect=FakeSystemd(temporary)):
                _configure_audit_exporter(1002, audit_applicable=False)
                self.assertIn('Environment=BASALTWATER_AUDIT_APPLICABLE=0\n', service_file.read_text(encoding='utf-8'))
                _configure_audit_exporter(1002, audit_applicable=True)
                self.assertIn('Environment=BASALTWATER_AUDIT_APPLICABLE=1\n', service_file.read_text(encoding='utf-8'))

    def test_service_uses_authoritative_browser_specific_installers(self):
        for host_command in ('basaltwater-web ca', 'sha256sum /example/public-ca.crt'):
            rendered = panel._render_certificate_trust({'url': 'https://example.test/basaltwater-ca.crt',
                'sha256': 'a' * 64, 'host_command': host_command})
            heading, scripts = rendered.split('<details class="trust-disclosure">', 1)
            self.assertIn('id="trust-heading"', heading)
            self.assertIn('data-trust-preset="arch:fish:chromium"', heading)
            self.assertIn('data-trust-browser', scripts)
            self.assertIn('certutil -A', scripts)
            self.assertIn('basaltwater-ca-' + 'a' * 64 + '.crt', scripts)
        for trust in ({'publicly_trusted': True}, {'status': 'unknown'}):
            self.assertNotIn('data-trust-preset', panel._render_certificate_trust(trust))
