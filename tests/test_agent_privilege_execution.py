"""Approved commands leave broker confinement without losing argv or one-shot claims."""

from __future__ import annotations

import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from common.service_tools import privilege_broker, privilege_command, privilege_job
from common.service_tools.privilege_approval_jobs import collect_log, parse_log_query, render_log
from lib.privilege_execution import ENVIRONMENT, JOB_HELPER, ExecutionResult
from lib.privilege_jobs import LOG, PAYLOAD, STATUS, JobStore
from lib.privilege_policy import MAX_MESSAGE, canonical
from tests.test_agent_privilege_broker import policy


class CommandExecutionTests(unittest.TestCase):
    def test_approved_directory_command_dispatches_to_the_supervised_helper(self):
        argv = ["/usr/bin/install", "-d", "-m", "0700", "-o", "agent", "/srv/archive"]
        with tempfile.TemporaryDirectory() as root:
            run = Mock(return_value=Mock(returncode=0))
            protect = Mock()
            jobs = JobStore(root + "/jobs", run=run, protect=protect)
            broker = privilege_broker.Broker(root + "/state.db", policy, jobs=jobs)
            self.addCleanup(broker.db.close)
            request = broker.request(1000, "command.run", {"argv": argv}, "Create private archive")
            self.assertFalse(broker.execute_next())
            run.assert_not_called()
            broker.decide(request["id"], request["digest"], True, "operator")
            self.assertTrue(broker.execute_next())
            self.assertFalse(broker.execute_next())
            run.assert_called_once()
            protect.assert_any_call(JOB_HELPER)
            dispatch = run.call_args.args[0]
            self.assertEqual(dispatch[0], "/usr/bin/systemd-run")
            self.assertNotIn("--wait", dispatch)
            self.assertIn("--collect", dispatch)
            self.assertIn("--property=KillMode=mixed", dispatch)
            self.assertIn("--property=Restart=no", dispatch)
            self.assertEqual(dispatch[-5:], ["--", "/usr/bin/python3", "-I", JOB_HELPER, request["id"]])
            self.assertNotIn("/srv/archive", dispatch)
            payload = Path(jobs.directory(request["id"]), PAYLOAD)
            self.assertEqual(json.loads(payload.read_text()), {"argv": argv, "runtime_seconds": 900})
            self.assertEqual(payload.stat().st_mode & 0o777, 0o600)
            self.assertEqual(broker.status(request["id"])["state"], "running")

    @patch.object(privilege_command.subprocess, "run", return_value=Mock(returncode=0))
    def test_helper_preserves_literal_arguments_and_fixed_environment(self, run):
        argv = ["/usr/bin/printf", "$HOME", "%n", "$(id)", "space here", "π"]
        self.assertEqual(privilege_command.execute_command(canonical(argv).encode()), 0)
        self.assertEqual(run.call_args.args[0], argv)
        self.assertEqual(run.call_args.kwargs["env"], ENVIRONMENT)
        for stream in ("stdin", "stdout", "stderr"):
            self.assertEqual(run.call_args.kwargs[stream], subprocess.DEVNULL)
        self.assertNotIn("shell", run.call_args.kwargs)

    @patch.object(privilege_command.subprocess, "run")
    def test_helper_rejects_malformed_or_oversize_payloads_before_effects(self, run):
        for data in (b"x" * (MAX_MESSAGE + 1), b"{", b"{}", b"[]", b'["sudo","id"]', b'["true","a\\n"]'):
            self.assertEqual(privilege_command.execute_command(data), 125)
        run.assert_not_called()

    @patch.object(privilege_command.subprocess, "run")
    def test_helper_maps_command_failure_signal_timeout_and_missing_program(self, run):
        for outcome, expected in ((Mock(returncode=7), 7), (Mock(returncode=-9), 137),
                                  (subprocess.TimeoutExpired("cmd", 60), 124), (FileNotFoundError(), 125)):
            run.side_effect = outcome if isinstance(outcome, Exception) else None
            run.return_value = outcome
            self.assertEqual(privilege_command.execute_command(b'["true"]'), expected)

    @patch.object(privilege_command.os, "geteuid", return_value=1000)
    @patch.object(privilege_command, "execute_command")
    def test_unprivileged_helper_never_reads_or_executes_input(self, execute, _uid):
        with patch.object(privilege_command.sys, "stdin", Mock(buffer=io.BytesIO(b'["true"]'))):
            self.assertEqual(privilege_command.main(), 125)
        execute.assert_not_called()

    def test_broker_failures_report_metadata_without_privileged_output(self):
        plan = {"operation": "software.install", "argv": ["true"]}
        with patch.object(privilege_broker, "protected_path", side_effect=ValueError("unsafe helper")), \
                patch.object(privilege_broker.subprocess, "run") as run:
            self.assertEqual(privilege_broker.execute(plan).failure, "executor_unavailable")
            run.assert_not_called()
        with patch.object(privilege_broker, "protected_path"), \
                patch.object(privilege_broker.subprocess, "run", return_value=Mock(returncode=7, stderr="secret")) as run:
            self.assertEqual(privilege_broker.execute(plan), ExecutionResult("failed", 7, "nonzero_exit"))
            run.side_effect = subprocess.TimeoutExpired("cmd", 80)
            self.assertEqual(privilege_broker.execute(plan).state, "uncertain")
            run.side_effect = None
            run.return_value.returncode = -9
            self.assertEqual(privilege_broker.execute(plan), ExecutionResult("uncertain", -9, "executor_signal"))

    def test_script_result_is_reconciled_after_restart_and_output_respects_approval(self):
        run = Mock(return_value=Mock(returncode=0))
        protect = Mock()
        with tempfile.TemporaryDirectory() as root:
            jobs = JobStore(root + "/jobs", run=run, protect=protect)
            database = root + "/state.db"
            broker = privilege_broker.Broker(database, policy, jobs=jobs)
            script = 'printf "index ready\\n" > "$BASALTWATER_STATUS_FILE"\nprintf "stdout\\n"\nprintf "stderr\\n" >&2\nexit 7\n'
            request = broker.request(1000, "script.run", {"interpreter": "/bin/sh", "script": script}, "Build index")
            identifier = request["id"]
            broker.decide(identifier, request["digest"], True, "operator")
            broker.execute_next()
            broker.db.close()
            # Execute the real helper as the test user with disposable state.
            self.assertEqual(privilege_job.run_job(identifier, jobs.root, protect=protect), 1)
            self.assertEqual(privilege_job.run_job(identifier, jobs.root, protect=protect), 125)
            broker = privilege_broker.Broker(database, policy, jobs=jobs)
            try:
                self.assertEqual(broker.poll_jobs(), 1)
                execution = broker.status(identifier)["execution"]
                self.assertEqual((execution["state"], execution["exit_code"], execution["failure"]),
                                 ("failed", 7, "nonzero_exit"))
                self.assertEqual(execution["job"]["summary"], "index ready")
                self.assertEqual(broker.log(identifier, 0)["data"], "stdout\nstderr\n")
                self.assertIsNone(broker.status(identifier, 1000)["execution"]["job"]["summary"])
                with self.assertRaises(PermissionError):
                    broker.log(identifier, 0, 1000)
                run.assert_called_once()
            finally:
                broker.db.close()

    def test_unconfirmed_stop_leaves_job_running_and_natural_result_intact(self):
        run = Mock(return_value=Mock(returncode=0))
        protect = Mock()
        with tempfile.TemporaryDirectory() as root:
            jobs = JobStore(root + "/jobs", run=run, protect=protect)
            broker = privilege_broker.Broker(root + "/state.db", policy, jobs=jobs)
            self.addCleanup(broker.db.close)
            request = broker.request(1000, "command.run", {"argv": ["/usr/bin/false"], "output": "requester"}, "Check exit status")
            identifier = request["id"]
            broker.decide(identifier, request["digest"], True, "operator")
            broker.execute_next()
            run.return_value.returncode = 1
            with self.assertRaises(OSError):
                broker.stop(identifier, "operator")
            self.assertEqual(broker.status(identifier)["state"], "running")
            run.return_value.returncode = 0
            self.assertEqual(broker.stop(identifier, "operator")["state"], "stopping")
            self.assertEqual(privilege_job.run_job(identifier, jobs.root, protect=protect), 1)
            broker.poll_jobs()
            self.assertEqual(broker.status(identifier)["execution"]["failure"], "nonzero_exit")
            self.assertTrue(broker.log(identifier, 0, 1000)["complete"])

    def test_delayed_launch_is_reconciled_after_a_restart_with_no_initial_unit(self):
        for launch_reply in (subprocess.TimeoutExpired("systemd-run", 30), Mock(returncode=-9), Mock(returncode=1)):
            with self.subTest(launch_reply=launch_reply), tempfile.TemporaryDirectory() as root:
                run = Mock(side_effect=[launch_reply, Mock(returncode=0, stdout="ActiveState=inactive\nJob=\n")])
                protect = Mock()
                jobs = JobStore(root + "/jobs", run=run, protect=protect)
                database = root + "/state.db"
                broker = privilege_broker.Broker(database, policy, jobs=jobs)
                request = broker.request(1000, "command.run", {"argv": ["/usr/bin/true"]}, "Check launch")
                identifier = request["id"]
                broker.decide(identifier, request["digest"], True, "operator")
                broker.execute_next()
                broker.db.close()
                broker = privilege_broker.Broker(database, policy, jobs=jobs)
                try:
                    self.assertEqual(broker.poll_jobs(), 0)
                    self.assertEqual(broker.status(identifier)["state"], "running")
                    self.assertEqual(privilege_job.run_job(identifier, jobs.root, protect=protect), 0)
                    self.assertEqual(broker.poll_jobs(), 1)
                    self.assertEqual(broker.status(identifier)["state"], "succeeded")
                    self.assertEqual(run.call_count, 2)
                finally:
                    broker.db.close()

    def test_overdue_job_keeps_its_slot_during_a_manager_outage_or_queued_start(self):
        with tempfile.TemporaryDirectory() as root:
            run = Mock(return_value=Mock(returncode=0))
            jobs = JobStore(root + "/jobs", run=run, protect=Mock())
            broker = privilege_broker.Broker(root + "/state.db", lambda: {**policy(), "ttl_seconds": 3600}, jobs=jobs)
            self.addCleanup(broker.db.close)
            requests = [broker.request(1000, "command.run", {"argv": ["/usr/bin/true"]}, "Check slot")
                        for _ in range(2)]
            for request in requests:
                broker.decide(request["id"], request["digest"], True, "operator")
            identifier = requests[0]["id"]
            broker.execute_next()
            job = broker.status(identifier)["execution"]["job"]
            overdue = job["started"] + job["runtime_seconds"] + 1000
            with patch.object(privilege_broker.time, "time", return_value=overdue), \
                    patch.object(privilege_broker, "MAX_RUNNING_JOBS", 1), \
                    patch.object(privilege_broker.time, "monotonic") as clock:
                for index, state in enumerate((Mock(returncode=1), Mock(returncode=0, stdout="ActiveState=active\nJob=\n"),
                                               Mock(returncode=0, stdout="ActiveState=inactive\nJob=42\n"))):
                    clock.return_value = 100 + index * 30
                    run.return_value = state
                    self.assertEqual(broker.poll_jobs(), 0)
                    self.assertTrue(broker.status(identifier)["execution"]["job"]["result_overdue"])
                    self.assertTrue(broker.log(identifier, 0)["result_overdue"])
                    self.assertFalse(broker.execute_next())
                run.return_value = Mock(returncode=0, stdout="ActiveState=inactive\nJob=\n")
                clock.return_value += 30
                self.assertEqual(broker.poll_jobs(), 1)
                self.assertEqual(broker.status(identifier)["execution"]["failure"], "job_interrupted")
                self.assertTrue(broker.execute_next())

    def test_log_pages_and_download_snapshot_use_byte_boundaries(self):
        with tempfile.TemporaryDirectory() as root:
            jobs = JobStore(root + "/jobs", run=Mock(return_value=Mock(returncode=0)), protect=Mock())
            broker = privilege_broker.Broker(root + "/state.db", policy, jobs=jobs)
            self.addCleanup(broker.db.close)
            request = broker.request(1000, "command.run", {"argv": ["/usr/bin/true"]}, "Check paging")
            identifier = request["id"]
            broker.decide(identifier, request["digest"], True, "operator")
            broker.execute_next()
            directory = Path(jobs.directory(identifier))
            output = directory / LOG
            original = "é" * 6001
            output.write_text(original, encoding="utf-8")
            (directory / STATUS).symlink_to(directory / "missing")
            latest = broker.log(identifier, None)
            self.assertTrue(0 < latest["next_offset"] - latest["offset"] < privilege_broker.LOG_CHUNK_BYTES)
            self.assertIsNone(latest["summary"])
            rendered = render_log(identifier, latest, "token", follow=True)
            self.assertIn(f'?before={latest["offset"]}', rendered)
            previous = broker.log(identifier, **parse_log_query(f'before={latest["offset"]}'))
            self.assertEqual(previous["next_offset"], latest["offset"])
            self.assertIn(f'?offset={latest["offset"]}', render_log(identifier, previous, "token", follow=False))

            def append_during_download(message):
                result = broker.dispatch(message, 999, approval=True)
                if message["offset"] == 0:
                    with output.open("a", encoding="utf-8") as stream:
                        stream.write("more output")
                return result

            self.assertEqual(collect_log(append_during_download, identifier), original)

    def test_bounded_log_preserves_head_tail_and_utf8_paging(self):
        with tempfile.TemporaryDirectory() as root:
            run = Mock(return_value=Mock(returncode=0))
            protect = Mock()
            jobs = JobStore(root + "/jobs", run=run, protect=protect)
            broker = privilege_broker.Broker(root + "/state.db", policy, jobs=jobs)
            self.addCleanup(broker.db.close)
            request = broker.request(1000, "command.run",
                                     {"argv": ["/usr/bin/printf", "12é456789!"], "output": "requester"}, "Log test")
            identifier = request["id"]
            broker.decide(identifier, request["digest"], True, "operator")
            broker.execute_next()
            with patch.object(privilege_job, "LOG_HEAD_BYTES", 5), patch.object(privilege_job, "LOG_TAIL_BYTES", 2):
                self.assertEqual(privilege_job.run_job(identifier, jobs.root, protect=protect), 0)
            broker.poll_jobs()
            with patch.object(privilege_broker, "LOG_CHUNK_BYTES", 3):
                first = broker.log(identifier, 0, 1000)
                second = broker.log(identifier, first["next_offset"], 1000)
            self.assertEqual((first["data"], second["data"]), ("12", "é4"))
            whole = broker.log(identifier, 0, 1000)
            self.assertTrue(whole["truncated"])
            self.assertEqual(whole["data"], "12é4\n[basaltwater: 4 bytes of output omitted]\n9!")
