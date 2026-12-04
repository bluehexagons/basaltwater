"""Recovery reviews must bind one approved operation to unchanged evidence."""

from __future__ import annotations

import copy
import errno
import http.client
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from common.service_tools import data_control, data_job, privilege_broker, web_panel_data_actions as actions, web_panel_storage as storage
from common.service_tools.web_panel_admin import PanelAdmin
from common.service_tools.web_panel_features import PanelFeatures
from common.service_tools.web_panel_service import WebPanelHandler
from common.service_tools.web_panel_templates import panel_navigation
from lib.data_actions import DATA_HELPER, DATA_TIMEOUT, finding_revision, validate_data_action
from lib.data_client import RecoveryRequestUnconfirmed
from lib.operation_state import OperationStateError, OperationStateStore
from lib.privilege_execution import ExecutionResult
from lib.privilege_policy import MAX_MESSAGE, canonical, operation_plan
from sync.service_tools.scrub_findings import Findings, file_identity, remediate


def parameters() -> dict:
    return {"action": "repair", "directory": "/srv/archive", "database": "/srv/parity", "file": "/srv/archive/file.bin",
            "backup": "", "finding": "a" * 64, "job_id": "b" * 32}


def status() -> dict:
    return {"available": True, "blocked": False, "unit_state": "inactive", "latest": {}, "other_active": False}


def policy() -> dict:
    return {"version": 1, "machine": "a" * 32, "origin": "https://vm.example:9444", "requester_uid": 1000,
            "ttl_seconds": 300, "services": {}, "reboot": "deny", "commands": "approve"}


class DataActionContractTests(unittest.TestCase):
    def test_worker_exit_requests_export_without_changing_recovery_result(self):
        value = parameters()
        with patch("sys.argv", ["data_job.py", value["job_id"]]), \
             patch.object(data_job.os, "umask"), patch.object(data_job.signal, "signal"), \
             patch.object(data_job, "consume_data_job", return_value=value), \
             patch.object(data_job, "run_action", return_value=1) as recover, \
             patch.object(data_job.subprocess, "run", side_effect=subprocess.TimeoutExpired([], 3)) as export:
            self.assertEqual(data_job.main(), 1)
        recover.assert_called_once_with(value)
        export.assert_called_once()
        self.assertEqual(export.call_args.args[0][-3:], ["--no-block", "start", "basaltwater-web-panel-audit.service"])

    def test_direct_dispatch_requires_the_new_worker_record(self):
        value = parameters()
        request = {"action": "data-submit", "parameters": value}
        clock = SimpleNamespace(monotonic=Mock(), sleep=Mock())
        with patch.object(data_control, "snapshot", return_value=status()) as snapshot, \
             patch.object(data_control, "stage_data_job") as stage, \
             patch.object(data_control, "job_recorded") as recorded, \
             patch.object(data_control.subprocess, "run") as run, \
             patch.object(data_control, "time", clock):
            recorded.return_value = False
            clock.monotonic.side_effect = [0, data_control.START_TIMEOUT]
            with self.assertRaisesRegex(data_control.WorkerStartUnconfirmed, "did not record this job"):
                data_control.dispatch(request)
            run.assert_called_once()
            recorded.assert_called_once_with(value["job_id"])

            recorded.side_effect = [False, True]
            clock.monotonic.side_effect = [0, 1]
            self.assertEqual(data_control.dispatch(request), {"job_id": value["job_id"]})
            clock.sleep.assert_called_once()

            snapshot.return_value = {**status(), "latest": {"parameters": value}}
            with self.assertRaisesRegex(ValueError, "already recorded"):
                data_control.dispatch(request)
            self.assertEqual(stage.call_count, 2)
            self.assertEqual(run.call_count, 2)

    def test_reviewed_plan_is_typed_and_dispatched_with_a_deadline(self):
        value = parameters()
        plan = operation_plan(policy(), 1000, "data.run", value)
        self.assertEqual(plan["mode"], "approve")
        self.assertEqual(operation_plan(policy(), 1000, "data.run", {**value, "action": "verify"})["mode"], "allow")
        self.assertIn(f"--property=RuntimeMaxSec={DATA_TIMEOUT}", plan["argv"])
        self.assertIn(DATA_HELPER, plan["argv"])
        self.assertEqual(plan["argv"][-1], value["job_id"])
        self.assertNotIn(value["file"], plan["argv"])
        self.assertIn("retain originals", plan["effect"])
        with patch.object(privilege_broker, "protected_path"), patch.object(privilege_broker, "stage_data_job") as stage, patch.object(privilege_broker, "data_job_status", return_value=status()), patch.object(privilege_broker, "routine_job_status", return_value=status()), patch.object(privilege_broker.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as run:
            self.assertEqual(privilege_broker.execute(plan), ExecutionResult("dispatched", exit_code=0))
            self.assertEqual(run.call_args.args[0], plan["argv"])
            stage.assert_called_once_with(value)
        for field, invalid in (("action", "shell"), ("file", "/srv/archive/../other"), ("file", "/srv/parity/file.bin"),
                               ("file", "/etc/shadow"), ("directory", "/"), ("backup", "/tmp/copy"), ("finding", ""), ("job_id", "../job")):
            with self.subTest(field=field, invalid=invalid), self.assertRaises(ValueError):
                validate_data_action({**value, field: invalid})
        with self.assertRaises(ValueError):
            validate_data_action({**value, "command": "sh"})
        with self.assertRaises(ValueError):
            validate_data_action({**value, "action": "restore"})

    def test_confirmed_recovery_waits_for_decision_and_status_is_owned(self):
        with tempfile.TemporaryDirectory() as directory:
            runner = Mock(return_value=ExecutionResult("dispatched", exit_code=0))
            broker = privilege_broker.Broker(str(Path(directory) / "requests.db"), policy_loader=policy, runner=runner)
            self.addCleanup(broker.db.close)
            request = broker.request(1000, "data.run", parameters(), "Repair reviewed file")
            self.assertEqual(request["state"], "pending")
            with self.assertRaises(PermissionError):
                broker.dispatch({"action": "decide", "id": request["id"], "digest": request["digest"],
                                 "approve": True, "actor": "operator"}, 1000)
            self.assertFalse(broker.execute_next())
            with self.assertRaises(ValueError):
                broker.request(1000, "data.run", {**parameters(), "job_id": "c" * 32}, "Second repair")
            with patch.object(privilege_broker, "data_job_status", return_value=status()), patch.object(privilege_broker, "routine_job_status", return_value=status()):
                result = broker.dispatch({"action": "data-status"}, 1000)
                self.assertEqual(result["requests"][0]["parameters"], parameters())
                with self.assertRaises(PermissionError):
                    broker.dispatch({"action": "data-status"}, 1001)
            with self.assertRaises(ValueError):
                broker.decide(request["id"], "0" * 64, True, "operator")
            self.assertFalse(broker.execute_next())
            broker.decide(request["id"], request["digest"], True, "operator")
            with self.assertRaises(ValueError):
                broker.decide(request["id"], request["digest"], True, "operator")
            self.assertTrue(broker.execute_next())
            self.assertFalse(broker.execute_next())
            runner.assert_called_once_with(request["plan"])

    def test_pre_upgrade_policy_approval_cannot_dispatch_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            runner = Mock()
            broker = privilege_broker.Broker(str(Path(directory) / "requests.db"), policy_loader=policy, runner=runner)
            self.addCleanup(broker.db.close)
            old_plan = {**operation_plan(policy(), 1000, "data.run", parameters()), "mode": "allow"}
            with patch.object(privilege_broker, "operation_plan", return_value=old_plan):
                request = broker.request(1000, "data.run", parameters(), "Queued under previous policy")
            self.assertEqual(request["state"], "approved")
            self.assertTrue(broker.execute_next())
            self.assertEqual(broker.status(request["id"])["state"], "invalidated")
            runner.assert_not_called()

    def test_setup_recovery_blocks_dispatch_before_staging_or_launch(self):
        plan = operation_plan(policy(), 1000, "data.run", parameters())
        for blocked in (True, None):
            snapshot = {**status(), "blocked": blocked}
            if blocked is None:
                snapshot.pop("blocked")
            with self.subTest(blocked=blocked), \
                 patch.object(privilege_broker, "protected_path"), \
                 patch.object(privilege_broker, "data_job_status", return_value=snapshot), \
                 patch.object(privilege_broker, "stage_data_job") as stage, \
                 patch.object(privilege_broker.subprocess, "run") as run:
                self.assertEqual(privilege_broker.execute(plan).failure, "action_unavailable")
                stage.assert_not_called()
                run.assert_not_called()

    def test_large_batches_keep_newest_request_visible_and_cancellable(self):
        value = {"action": "quarantine", "directory": "/srv/archive", "database": "/srv/parity", "job_id": "a" * 32,
                 "items": [{"file": "/srv/archive/" + "segment/" * 92 + str(index), "finding": "a" * 64} for index in range(10)]}
        with tempfile.TemporaryDirectory() as directory:
            runner = Mock(return_value=ExecutionResult("dispatched", exit_code=0))
            broker = privilege_broker.Broker(str(Path(directory) / "requests.db"), policy_loader=policy, runner=runner)
            self.addCleanup(broker.db.close)
            first = broker.request(1000, "data.run", value, "First reviewed batch")
            broker.decide(first["id"], first["digest"], True, "operator")
            self.assertTrue(broker.execute_next())
            newest = broker.request(1000, "data.run", {**value, "job_id": "b" * 32}, "Next reviewed batch")
            latest = {"parameters": value, "status": "findings", "started": 1, "finished": 2,
                      "items": [{"index": index, "status": "unresolved", "failure": "read_only"} for index in range(10)]}
            with patch.object(privilege_broker, "data_job_status", return_value={**status(), "latest": latest}), \
                 patch.object(privilege_broker, "routine_job_status", return_value=status()):
                result = broker.dispatch({"action": "data-status"}, 1000)
            self.assertLessEqual(len((canonical({"ok": True, "result": result}) + "\n").encode()), MAX_MESSAGE)
            self.assertEqual(result["requests"][0]["id"], newest["id"])
            self.assertTrue(result["outstanding"])
            self.assertEqual(result["latest"], latest)
            self.assertEqual(result["requests"][0]["target_count"], 10)
            self.assertEqual(broker.status(newest["id"], 1000)["plan"]["parameters"]["items"], value["items"])
            self.assertEqual(broker.cancel(newest["id"], 1000)["state"], "cancelled")

    def test_oversized_legacy_worker_result_does_not_hide_request_or_break_status(self):
        with tempfile.TemporaryDirectory() as directory:
            broker = privilege_broker.Broker(str(Path(directory) / "requests.db"), policy_loader=policy)
            self.addCleanup(broker.db.close)
            request = broker.request(1000, "data.run", parameters(), "Reviewed repair")
            # Old/manual workers can write valid single-file parameters larger
            # than a broker-accepted request; status must still fit the socket.
            long_path = "/srv/" + "\u4e00" * 900
            large = {**parameters(), "action": "restore", "directory": long_path,
                     "database": long_path + "/parity", "file": long_path + "/file", "backup": "/backup/" + "\u4e00" * 900}
            latest = {"parameters": large, "status": "failed", "failure": "execution_rejected"}
            validate_data_action(large)
            with patch.object(privilege_broker, "data_job_status", return_value={**status(), "latest": latest}), \
                 patch.object(privilege_broker, "routine_job_status", return_value=status()):
                result = broker.dispatch({"action": "data-status"}, 1000)
            self.assertLessEqual(len((canonical({"ok": True, "result": result}) + "\n").encode()), MAX_MESSAGE)
            self.assertEqual(result["requests"][0]["id"], request["id"])
            self.assertTrue(result["latest_omitted"])


class DataRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.enterContext(patch.object(data_job, "STATE_DIR", str(self.root)))
        self.directory, self.database = self.root / "data", self.root / "parity"
        self.directory.mkdir()
        self.database.mkdir()
        self.file = self.directory / "file.bin"
        self.file.write_bytes(b"damaged data")
        self.report = Findings(str(self.directory), str(self.database))
        self.report.record("file.bin", {"category": "repairable", "file_identity": file_identity(str(self.file)), "evidence": "PRIVATE EVIDENCE"})
        self.saved = {"username": "root", "scrub_specs": [[str(self.directory), str(self.database), "10%", "weekly"]]}
        self.value = {**parameters(), "directory": str(self.directory), "database": str(self.database), "file": str(self.file),
                      "finding": finding_revision(self.report.data["files"]["file.bin"])}

    def test_approved_repair_uses_existing_staged_recovery(self):
        with patch("sync.service_tools.scrub_manage.remediate", return_value={"category": "healthy"}) as remediate:
            self.assertEqual(data_job.recover(self.value, self.saved), ({"file": str(self.file), "category": "healthy"}, 0))
        remediate.assert_called_once_with(str(self.file), str(self.directory), str(self.database), 10, "repair", backup=None,
                                          reviewed_identity=file_identity(str(self.file)))

    def test_legacy_export_remains_reviewable_after_an_unchanged_recheck(self):
        entry = self.report.data["files"]["file.bin"]
        entry.pop("review_changed_at")
        self.report.save()
        value = {**self.value, "action": "accept", "finding": finding_revision(entry)}
        identity = file_identity(str(self.file))
        with patch("sync.service_tools.scrub_findings.stamp", return_value="2026-01-02T03:04:05+00:00"), \
             patch("sync.service_tools.scrub_manage.remediate", return_value={"category": "healthy"}) as remediate:
            self.report.record("file.bin", {"category": "repairable", "file_identity": identity})
            self.assertEqual(self.report.data["files"]["file.bin"]["last_checked"], "2026-01-02T03:04:05+00:00")
            self.assertEqual(data_job.recover(value, self.saved)[1], 0)
        remediate.assert_called_once_with(str(self.file), str(self.directory), str(self.database), 10, "accept",
                                          backup=None, reviewed_identity=identity)

    def test_remediation_rechecks_reviewed_identity_before_retaining_or_staging(self):
        reviewed = file_identity(str(self.file))
        self.file.write_bytes(b"changed in the handoff to remediation")
        with self.assertRaisesRegex(ValueError, "changed after recovery review"):
            remediate(str(self.file), str(self.directory), str(self.database), 10, "accept", reviewed_identity=reviewed)
        self.assertEqual(list((self.database / ".basaltwater-scrub").iterdir()), [Path(self.report.path)])

    def test_changed_finding_file_or_configuration_rejects_before_recovery(self):
        with patch("sync.service_tools.scrub_manage.remediate") as remediate:
            self.file.write_bytes(b"changed after review")
            with self.assertRaisesRegex(data_job.DataJobRejected, "file_changed"):
                data_job.recover(self.value, self.saved)
            self.report.record("file.bin", {"category": "unrepairable"})
            with self.assertRaisesRegex(data_job.DataJobRejected, "finding_changed"):
                data_job.recover(self.value, self.saved)
            self.report.record("file.bin", {"category": "repairable"})
            with self.assertRaisesRegex(data_job.DataJobRejected, "finding_changed"):
                data_job.recover(self.value, self.saved)
            with self.assertRaisesRegex(ValueError, "No configured scrub job"):
                data_job.recover(self.value, {"scrub_specs": []})
            remediate.assert_not_called()

    def test_legacy_identity_requires_verify_and_verify_updates_report(self):
        del self.report.data["files"]["file.bin"]["file_identity"]
        self.report.save()
        value = {**self.value, "finding": finding_revision(self.report.data["files"]["file.bin"])}
        with self.assertRaisesRegex(data_job.DataJobRejected, "identity_unavailable"):
            data_job.recover(value, self.saved)
        self.report.record("file.bin", {"category": "unrepairable"})
        with patch("sync.service_tools.scrub_manage.examine", return_value={"category": "healthy"}):
            result, code = data_job.recover({**value, "action": "verify"}, self.saved)
        self.assertEqual(code, 0)
        self.assertEqual(result["category"], "healthy")
        self.assertFalse(Findings(str(self.directory), str(self.database)).active("file.bin"))

    def run_job(self, recover=None):
        return self.enterContext(patch.multiple(data_job, DATA_STATE=str(self.root / "job.json"), LOCK_FILE=str(self.root / "storage.lock"),
            protected_path=Mock(), can_manage_system_services=Mock(return_value=True),
            load_setup_config=Mock(return_value=self.saved), recover=recover or Mock(return_value=({"category": "healthy", "evidence": "PRIVATE EVIDENCE"}, 0))))

    def run_root_job(self, value):
        # Model root-owned temporary lock inodes as well as the root worker's
        # effective UID, while keeping actual writes inside the fixture.
        fstat = os.fstat
        def root_owned(descriptor):
            fields = list(fstat(descriptor))
            fields[4] = 0
            return os.stat_result(fields)
        with patch.object(data_job.os, "geteuid", return_value=0), patch.object(data_job.os, "fstat", side_effect=root_owned):
            return data_job.run_action(value)

    def test_job_retains_only_safe_results_and_rejects_replay(self):
        self.run_job()
        self.assertEqual(self.run_root_job(self.value), 0)
        with self.assertRaisesRegex(ValueError, "already claimed"):
            self.run_root_job(self.value)
        raw = (self.root / "job.json").read_text()
        self.assertNotIn("PRIVATE EVIDENCE", raw)
        self.assertEqual(os.stat(self.root / "job.json").st_mode & 0o777, 0o600)
        with patch.object(data_job, "_unit_state", return_value="inactive"):
            self.assertEqual(data_job.job_status()["latest"]["status"], "succeeded")

    def test_failure_is_redacted_and_storage_lock_blocks_effects(self):
        recover = Mock(side_effect=ValueError("PRIVATE EVIDENCE"))
        self.run_job(recover=recover)
        self.assertEqual(self.run_root_job(self.value), 1)
        self.assertNotIn("PRIVATE EVIDENCE", (self.root / "job.json").read_text())
        recover.reset_mock()
        with data_job.OperationLock(data_job.LOCK_FILE) as lock:
            self.assertTrue(lock.acquire())
            self.assertEqual(self.run_root_job({**self.value, "job_id": "d" * 32}), 1)
        recover.assert_not_called()
        self.assertEqual(json.loads((self.root / "job.json").read_text())["failure"], "storage_busy")

    def test_recovery_space_preflight_reports_no_space_without_staging(self):
        self.run_job(recover=data_job.recover)
        with patch("sync.service_tools.scrub_findings.shutil.disk_usage", return_value=SimpleNamespace(free=0)):
            self.assertEqual(self.run_root_job({**self.value, "action": "accept"}), 1)
        self.assertEqual(json.loads((self.root / "job.json").read_text())["failure"], "no_space")
        self.assertFalse(list((self.database / ".basaltwater-scrub").glob("recovery-*")))

    def test_unreadable_original_reports_io_error_without_accepting_a_baseline(self):
        self.run_job(recover=data_job.recover)
        original = self.file.read_bytes()
        with patch("sync.service_tools.scrub_findings.shutil.copy2", side_effect=OSError(errno.EIO, "PRIVATE path")):
            self.assertEqual(self.run_root_job({**self.value, "action": "accept"}), 1)
        latest = data_job._record()
        self.assertEqual(latest["failure"], "io_error")
        self.assertIn("Storage returned an I/O error", actions.render_status({**status(), "latest": latest}))
        self.assertNotIn("PRIVATE", (self.root / "job.json").read_text())
        self.assertEqual(self.file.read_bytes(), original)
        self.assertFalse(list(self.database.rglob("active.json")))

    def test_interrupted_or_racing_status_never_reports_completion(self):
        record = {"parameters": self.value, "status": "running"}
        with patch.object(data_job, "_record", return_value=copy.deepcopy(record)), patch.object(data_job, "_unit_state", return_value="inactive"), patch.object(data_job, "can_manage_system_services", return_value=True):
            self.assertEqual(data_job.job_status()["latest"]["status"], "interrupted")
        with patch.object(data_job, "_record", side_effect=[record, {}]), patch.object(data_job, "_unit_state", return_value="inactive"):
            self.assertFalse(data_job.job_status()["available"])

    def test_setup_guard_blocks_recovery_before_configuration_or_storage_reads(self):
        self.run_job()
        marker = str(self.root / "setup-operation.json")
        with OperationStateStore(marker).ownership() as owner:
            owner.begin("storage_routines", "localhost", "saving")
        before = Path(marker).read_bytes()
        self.assertEqual(self.run_root_job(self.value), 1)
        data_job.recover.assert_not_called()
        data_job.load_setup_config.assert_not_called()
        self.assertEqual(Path(marker).read_bytes(), before)
        with patch.object(data_job, "_unit_state", return_value="inactive"):
            snapshot = data_job.job_status()
        self.assertTrue(snapshot["blocked"])
        self.assertEqual(snapshot["latest"]["failure"], "setup_recovery_required")

    def test_setup_and_recovery_exclude_each_other_for_the_entire_operation(self):
        self.run_job()
        marker = str(self.root / "setup-operation.json")
        with OperationStateStore(marker).ownership():
            self.assertEqual(self.run_root_job(self.value), 1)
        self.assertEqual(data_job._record()["failure"], "storage_busy")
        data_job.recover.assert_not_called()
        data_job.load_setup_config.assert_not_called()
        def recovering(_parameters, saved):
            self.assertEqual(saved, self.saved)
            with self.assertRaises(OperationStateError):
                with OperationStateStore(marker).ownership():
                    self.fail("Concurrent setup must be excluded during recovery")
            return {"category": "healthy"}, 0
        data_job.recover.side_effect = recovering
        self.assertEqual(self.run_root_job({**self.value, "job_id": "c" * 32}), 0)
        self.assertFalse(Path(marker).exists())

    def test_unreadable_setup_guard_makes_status_unavailable(self):
        self.run_job()
        original = os.lstat
        def unreadable(path, *args, **kwargs):
            if path == str(self.root / "setup-operation.json"):
                raise PermissionError("Unreadable marker")
            return original(path, *args, **kwargs)
        with patch.object(data_job.os, "lstat", side_effect=unreadable), \
             patch.object(data_job, "_unit_state", return_value="inactive"):
            snapshot = data_job.job_status()
        self.assertFalse(snapshot["available"])
        self.assertTrue(snapshot["blocked"])

    def test_private_payload_preserves_literal_paths_and_is_consumed_once(self):
        self.run_job()
        value = {**self.value, "file": str(self.directory / "$HOME-%n.bin")}
        data_job.stage_data_job(value)
        path = Path(data_job._payload_path(value["job_id"]))
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with self.assertRaisesRegex(ValueError, "already exists"):
            data_job.stage_data_job(value)
        self.assertEqual(data_job.consume_data_job(value["job_id"]), value)
        self.assertFalse(path.exists())
        with self.assertRaises(FileNotFoundError):
            data_job.consume_data_job(value["job_id"])


class DataReviewTests(unittest.TestCase):
    def setUp(self):
        self.admin = PanelAdmin({"host": "vm.example", "services": []})
        self.manager = actions.PanelData()
        self.state = SimpleNamespace(manifest={"host": "vm.example"}, admin=self.admin, data=self.manager, csrf_token="csrf",
            features=PanelFeatures, navigation=lambda current: panel_navigation(current=current))

    def fields(self):
        return {key: value for key, value in parameters().items() if key != "job_id"}

    def test_confirmation_single_use_and_lost_response_never_replay(self):
        ticket, _ = self.manager.prepare(self.fields())
        with patch.object(actions, "exchange", side_effect=[status(), OSError("Lost response")]) as exchange:
            with self.assertRaises(OSError):
                self.manager.submit(ticket, "CHANGE FILE")
            with self.assertRaises(ValueError):
                self.manager.submit(ticket, "CHANGE FILE")
            self.assertEqual(exchange.call_count, 2)
            self.assertEqual(exchange.call_args.args[0]["action"], "data-submit")
        for action in ("repair", "restore", "accept"):
            fields = {**self.fields(), "action": action, "backup": "/srv/backup/file.bin" if action == "restore" else ""}
            ticket, value = self.manager.prepare(fields)
            with patch.object(actions, "exchange") as exchange, self.assertRaises(ValueError):
                self.manager.submit(ticket, "")
            exchange.assert_not_called()
            self.assertEqual(self.manager.reviewed(ticket), value)

    def test_busy_unavailable_and_expired_reviews_cannot_request_recovery(self):
        for snapshot in ({**status(), "unit_state": "active"}, {**status(), "available": False},
                         {**status(), "other_active": True}, {**status(), "blocked": True},
                         {key: value for key, value in status().items() if key != "blocked"}):
            ticket, _ = self.manager.prepare(self.fields())
            with patch.object(actions, "exchange", return_value=snapshot) as exchange, self.assertRaises(ValueError):
                self.manager.submit(ticket, "CHANGE FILE")
            exchange.assert_called_once_with({"action": "data-status"})
        ticket, _ = self.manager.prepare(self.fields())
        with patch.object(actions.time, "monotonic", return_value=float("inf")), patch.object(actions, "exchange") as exchange, self.assertRaises(ValueError):
            self.manager.submit(ticket, "CHANGE FILE")
        exchange.assert_not_called()

    def handler(self, path, values):
        handler = object.__new__(WebPanelHandler)
        handler.state, handler.path = self.state, path
        body = urlencode(values, doseq=True).encode()
        handler.headers = http.client.HTTPMessage()
        handler.headers["Content-Length"] = str(len(body))
        handler.rfile, handler.wfile = io.BytesIO(body), io.BytesIO()
        handler._send = Mock()
        return handler

    def test_http_review_and_confirm_dispatch_without_broker(self):
        with patch.object(actions, "exchange", return_value=status()) as exchange, patch.object(storage, "load_storage_snapshot", return_value={"available": False}):
            handler = self.handler("/actions/data/review", {"csrf": "csrf", **self.fields()})
            handler.do_POST()
            self.assertEqual(handler._send.call_args.args[0], 200)
            document = handler._send.call_args.args[1]
            ticket = re.search(r'name="ticket" value="([^"]+)"', document).group(1)
            self.assertIn("CHANGE FILE", document)
            self.assertTrue(all(call.args[0]["action"] == "data-status" for call in exchange.call_args_list))
        job_id = self.manager.reviewed(ticket)["job_id"]
        with patch.object(actions, "exchange", side_effect=[status(), {"job_id": job_id}]) as exchange:
            handler = self.handler("/actions/data/submit", {"csrf": "csrf", "ticket": ticket, "confirmation": "CHANGE FILE"})
            handler.do_POST()
            self.assertEqual(handler._send.call_args.args[0], 303)
            self.assertEqual(exchange.call_args.args[0]["action"], "data-submit")
            self.assertEqual(exchange.call_args.args[0]["parameters"]["file"], parameters()["file"])

    def test_http_missing_csrf_duplicate_or_extra_fields_cannot_submit(self):
        for values, expected in (({"ticket": "x"}, 403), ({"csrf": "csrf", "ticket": ["x", "y"], "confirmation": ""}, 400),
                                 ({"csrf": "csrf", "ticket": "x", "confirmation": "", "approve": "1"}, 400)):
            with patch.object(self.manager, "submit") as submit:
                handler = self.handler("/actions/data/submit", values)
                handler.do_POST()
                self.assertEqual(handler._send.call_args.args[0], expected)
                submit.assert_not_called()

    def test_invalid_review_explains_the_field_without_creating_a_request(self):
        with patch.object(actions, "exchange", return_value=status()) as exchange, patch.object(storage, "load_storage_snapshot", return_value={"available": False}):
            handler = self.handler("/actions/data/review", {"csrf": "csrf", **self.fields(), "action": "restore", "backup": "relative copy.bin"})
            handler.do_POST()
            self.assertEqual(handler._send.call_args.args[0], 422)
            self.assertIn("Data action paths must be absolute and normalized", handler._send.call_args.args[1])
            self.assertIn("Correct recovery inputs", handler._send.call_args.args[1])
            self.assertIn('value="relative copy.bin"', handler._send.call_args.args[1])
            self.assertIn('value="restore">Review restore', handler._send.call_args.args[1])
            self.assertTrue(all(call.args[0]["action"] == "data-status" for call in exchange.call_args_list))

    def test_http_confirmation_error_retains_the_review_and_lost_response_consumes_it(self):
        ticket, value = self.manager.prepare(self.fields())
        with patch.object(actions, "exchange", return_value=status()) as exchange, patch.object(storage, "load_storage_snapshot", return_value={"available": False}):
            handler = self.handler("/actions/data/submit", {"csrf": "csrf", "ticket": ticket, "confirmation": "wrong"})
            handler.do_POST()
            self.assertEqual(handler._send.call_args.args[0], 409)
            self.assertIn('name="ticket" value="' + ticket + '"', handler._send.call_args.args[1])
            self.assertEqual(self.manager.reviewed(ticket), value)
            self.assertTrue(all(call.args[0] == {"action": "data-status"} for call in exchange.call_args_list))
            exchange.side_effect = [status(), OSError("PRIVATE uncertain response"), status()]
            handler = self.handler("/actions/data/submit", {"csrf": "csrf", "ticket": ticket, "confirmation": "CHANGE FILE"})
            handler.do_POST()
            self.assertEqual(handler._send.call_args.args[0], 409)
            self.assertNotIn('name="ticket"', handler._send.call_args.args[1])
            self.assertNotIn("PRIVATE", handler._send.call_args.args[1])
            self.assertNotIn(ticket, self.manager.tickets)

            ticket, _ = self.manager.prepare(self.fields())
            message = "The worker did not record this job before the start deadline."
            exchange.side_effect = [status(), RecoveryRequestUnconfirmed(message), status()]
            handler = self.handler("/actions/data/submit", {"csrf": "csrf", "ticket": ticket, "confirmation": "CHANGE FILE"})
            handler.do_POST()
            self.assertEqual(handler._send.call_args.args[0], 409)
            self.assertIn(message, handler._send.call_args.args[1])
            self.assertNotIn(ticket, self.manager.tickets)
