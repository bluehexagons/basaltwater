"""Privilege requests never confer reusable or caller-controlled root authority."""

from __future__ import annotations

import argparse
import copy
from contextlib import closing, redirect_stdout
import io
import json
import os
import socketserver
import sqlite3
import struct
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import ANY, Mock, patch

from common.service_tools.privilege_broker import Broker, Handler, execute
from lib import privilege_client
from lib.privilege_client import (
    PrivilegeBrokerUnavailable, PrivilegeRequestRejected, PrivilegeRequestUnconfirmed,
    add_privilege_parser, run_privilege_command,
)
from lib.privilege_execution import ExecutionResult
from lib.privilege_policy import (
    DEFAULT_REQUEST_TTL_SECONDS, ID_PATTERN, MAX_MESSAGE, MAX_REQUEST_TTL_SECONDS,
    canonical, operation_plan, validate_policy,
)


def policy() -> dict:
    return {"version": 1, "machine": "a" * 32, "origin": "https://vm.example:9444",
            "requester_uid": 1000, "ttl_seconds": 300,
            "services": {"demo.service": "approve"}, "reboot": "approve", "commands": "approve"}


class BrokerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = os.path.join(self.directory.name, "state.db")
        self.policy = policy()
        self.runner = Mock(return_value=ExecutionResult("succeeded", exit_code=0))
        self.broker = Broker(self.path, lambda: copy.deepcopy(self.policy), self.runner)
        self.addCleanup(lambda: self.broker.db.close())

    def request(self):
        return self.broker.request(1000, "service.restart", {"unit": "demo.service"}, "Apply reviewed configuration")

    def test_approval_executes_once_and_keeps_audit(self):
        request = self.request()
        self.assertFalse(self.broker.execute_next())
        self.broker.decide(request["id"], request["digest"], True, "operator")
        self.assertTrue(self.broker.execute_next())
        self.assertFalse(self.broker.execute_next())
        self.runner.assert_called_once_with(request["plan"])
        with self.assertRaises(ValueError):
            self.broker.decide(request["id"], request["digest"], True, "operator")
        events = self.broker.db.execute("SELECT state FROM events ORDER BY sequence").fetchall()
        self.assertEqual([row[0] for row in events], ["pending", "approved", "executing", "succeeded"])

    def test_request_interface_cannot_approve_or_impersonate(self):
        request = self.request()
        with self.assertRaises(PermissionError):
            self.broker.dispatch({"action": "decide", "id": request["id"], "digest": request["digest"], "approve": True, "actor": "operator"}, 1000)
        with self.assertRaises(PermissionError):
            self.broker.status(request["id"], 1001)
        with self.assertRaises(PermissionError):
            self.broker.request(1001, "system.reboot", {}, "test")
        with patch("common.service_tools.privilege_broker.job_status", return_value={"blocked": {}}):
            with self.assertRaises(PermissionError):
                self.broker.dispatch({"action": "admin-status"}, 1001)
            command = self.broker.request(1000, "command.run", {"argv": ["/usr/bin/true", "private-argument"]}, "private-reason")
            result = self.broker.dispatch({"action": "admin-status"}, 1000)
        self.assertEqual(result["requests"], [])
        records = {row['id']: row for row in result['privilege_requests']}
        self.assertEqual(records[request['id']]['target'], 'demo.service')
        self.assertEqual(records[command['id']]['operation'], 'command.run')
        self.assertEqual(records[command['id']]['target'], '')
        self.assertEqual(records[command['id']]['expires'], command['expires'])
        self.assertNotIn('private-', canonical(result))
        self.assertNotIn('digest', canonical(result))
        self.runner.assert_not_called()

    def test_admin_status_bounds_owned_metadata_and_preserves_administration_gating(self):
        self.policy['origin'] = 'https://' + '.'.join(['a' * 63] * 3 + ['example']) + ':9444'
        for _ in range(25):
            request = self.broker.request(1000, 'admin.run', {'action': 'refresh'}, 'Reviewed maintenance')
            self.broker.cancel(request['id'], 1000)
        with self.broker.db:
            self.broker.db.execute('UPDATE requests SET uid=1001 WHERE id=?', (request['id'],))
        with patch('common.service_tools.privilege_broker.job_status', return_value={'blocked': {}}):
            result = self.broker.dispatch({'action': 'admin-status'}, 1000)
        self.assertEqual(len(result['requests']), 20)
        self.assertGreater(len(result['privilege_requests']), 0)
        self.assertLessEqual(len(result['privilege_requests']), 20)
        self.assertLessEqual(len(canonical({'ok': True, 'result': result}).encode()), MAX_MESSAGE)
        self.assertNotIn(request['id'], canonical(result))
        self.runner.assert_not_called()

    def test_owner_cancellation_is_durable_and_rejects_stale_approval(self):
        request = self.request()
        result = self.broker.dispatch({"action": "cancel", "id": request["id"]}, 1000)
        self.assertEqual(result["state"], "cancelled")
        self.assertEqual(result["actor"], "uid:1000")
        self.assertEqual(self.broker.cancel(request["id"], 1000)["state"], "cancelled")
        with self.assertRaises(ValueError):
            self.broker.decide(request["id"], request["digest"], True, "operator")
        self.broker.db.close()
        self.broker = Broker(self.path, lambda: self.policy, self.runner)
        self.assertEqual(self.broker.status(request["id"])["state"], "cancelled")
        self.assertFalse(self.broker.execute_next())
        self.runner.assert_not_called()
        events = self.broker.db.execute("SELECT state FROM events ORDER BY sequence").fetchall()
        self.assertEqual([row[0] for row in events], ["pending", "cancelled"])

    def test_active_requests_stay_visible_when_terminal_history_exceeds_the_queue_limit(self):
        pending, approved, executing = [self.request() for _ in range(3)]
        self.broker.decide(approved["id"], approved["digest"], True, "operator")
        with self.broker.db:
            self.broker._transition(executing["id"], "executing", "operator")
        for _ in range(25):
            self.broker.cancel(self.request()["id"], 1000)
        active_ids = {row["id"] for row in (pending, approved, executing)}
        review = self.broker.dispatch({"action": "list"}, 999, approval=True)["requests"]
        with patch("common.service_tools.privilege_broker.job_status", return_value={"blocked": {}}):
            administration = self.broker.dispatch({"action": "admin-status"}, 1000)["privilege_requests"]
        for records in (review, administration):
            self.assertEqual(len(records), 20)
            self.assertEqual({row["id"] for row in records[:3]}, active_ids)
            self.assertTrue(all(row["state"] == "cancelled" for row in records[3:]))
            self.assertEqual([row["created"] for row in records[3:]],
                             sorted((row["created"] for row in records[3:]), reverse=True))
        self.runner.assert_not_called()

    def test_cancellation_can_withdraw_approval_but_cannot_impersonate_an_owner(self):
        request = self.request()
        for message, uid, approval in (
            ({"action": "cancel", "id": request["id"]}, 1001, False),
            ({"action": "cancel", "id": request["id"], "uid": 1000}, 1000, False),
            ({"action": "cancel", "id": request["id"]}, 1000, True),
        ):
            with self.subTest(message=message, uid=uid), self.assertRaises(PermissionError):
                self.broker.dispatch(message, uid, approval=approval)
        self.broker.decide(request["id"], request["digest"], True, "operator")
        self.assertEqual(self.broker.cancel(request["id"], 1000)["state"], "cancelled")
        self.assertFalse(self.broker.execute_next())
        self.runner.assert_not_called()

    def test_cancellation_cannot_stop_or_relabel_a_claimed_action(self):
        request = self.request()
        self.broker.decide(request["id"], request["digest"], True, "operator")
        started, release = threading.Event(), threading.Event()
        def run(plan):
            started.set()
            release.wait(5)
            return ExecutionResult("succeeded", exit_code=0)
        self.broker.runner = run
        worker = threading.Thread(target=self.broker.execute_next)
        worker.start()
        try:
            self.assertTrue(started.wait(5))
            with self.assertRaisesRegex(ValueError, "claimed"):
                self.broker.cancel(request["id"], 1000)
            self.assertEqual(self.broker.status(request["id"])["state"], "executing")
        finally:
            release.set()
            worker.join(5)
        self.assertFalse(worker.is_alive())
        with self.assertRaisesRegex(ValueError, "claimed"):
            self.broker.cancel(request["id"], 1000)
        self.assertEqual(self.broker.status(request["id"])["state"], "succeeded")

    def test_expired_cancellation_is_a_noop_and_cancellation_keeps_hourly_quota(self):
        request = self.request()
        with patch("common.service_tools.privilege_broker.time.time", return_value=request["expires"] + 1):
            self.assertEqual(self.broker.cancel(request["id"], 1000)["state"], "expired")
        for _ in range(29):
            self.broker.cancel(self.request()["id"], 1000)
        with self.assertRaisesRegex(ValueError, "quota"):
            self.request()
        self.runner.assert_not_called()

    def test_no_caller_supplied_commands_or_extra_fields(self):
        for operation, parameters in (("shell", {}), ("system.reboot", {"argv": ["sh"]}),
                                      ("service.restart", {"unit": "--help"}),
                                      ("service.restart", {"unit": "other.service"})):
            with self.subTest(operation=operation, parameters=parameters), self.assertRaises((ValueError, PermissionError)):
                self.broker.request(1000, operation, parameters, "test")

    def test_exact_command_is_reviewable_and_requires_approval(self):
        request = self.broker.request(1000, "command.run", {"argv": ["/usr/bin/true"]}, "Verify command approval")
        self.assertEqual(request["plan"]["argv"], ["/usr/bin/true"])
        self.assertFalse(self.broker.execute_next())
        self.broker.decide(request["id"], request["digest"], True, "operator")
        execution = self.broker._unconfirmed_job(request["id"], request["plan"])
        with patch.object(self.broker.jobs, "start", return_value=execution) as start:
            self.assertTrue(self.broker.execute_next())
            self.assertFalse(self.broker.execute_next())
        start.assert_called_once_with(request["id"], request["plan"])
        self.assertEqual(self.broker.status(request["id"])["state"], "running")
        self.runner.assert_not_called()
        for argv in ([], ["sudo", "id"], ["bad command"], ["/bin/echo", "line\nbreak"]):
            with self.subTest(argv=argv), self.assertRaises(ValueError):
                self.broker.request(1000, "command.run", {"argv": argv}, "test")

    def test_review_digest_is_required(self):
        request = self.request()
        with self.assertRaises(ValueError):
            self.broker.decide(request["id"], "0" * 64, True, "operator")
        self.assertFalse(self.broker.execute_next())

    def test_unreviewable_oversize_response_never_creates_a_request(self):
        argv = ["true", *(["x" * 512] * 20)]
        message = {"action": "request", "operation": "command.run", "parameters": {"argv": argv}, "reason": "test"}
        self.assertLess(len(canonical(message).encode()), MAX_MESSAGE)
        with self.assertRaisesRegex(ValueError, "response size"):
            self.broker.request(1000, "command.run", {"argv": argv}, "test")
        self.assertEqual(self.broker.db.execute("SELECT count(*) FROM requests").fetchone()[0], 0)

    def test_changed_policy_invalidates_approval_and_execution(self):
        for before_approval in (True, False):
            request = self.request()
            if not before_approval:
                self.broker.decide(request["id"], request["digest"], True, "operator")
            self.policy["ttl_seconds"] += 1
            if before_approval:
                self.broker.decide(request["id"], request["digest"], True, "operator")
            else:
                self.broker.execute_next()
            self.assertEqual(self.broker.status(request["id"])["state"], "invalidated")
        self.runner.assert_not_called()

    def test_broker_indexes_and_event_driven_worker_wakeup(self):
        indexes = {
            row["name"]
            for row in self.broker.db.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        self.assertTrue(
            {
                "idx_requests_state_created",
                "idx_requests_state_expires",
                "idx_requests_uid_created",
                "idx_events_request_id",
            } <= indexes
        )
        self.assertEqual(self.broker.next_worker_wakeup(max_wait=30.0), 30.0)
        self.broker._work_event.clear()
        request = self.request()
        self.assertTrue(self.broker._work_event.is_set())
        wait_pending = self.broker.next_worker_wakeup(max_wait=30.0)
        self.assertGreaterEqual(wait_pending, 0.05)
        self.assertLessEqual(wait_pending, 30.0)
        self.broker._work_event.clear()
        self.broker.decide(request["id"], request["digest"], True, "operator")
        self.assertTrue(self.broker._work_event.is_set())
        self.assertEqual(self.broker.next_worker_wakeup(max_wait=30.0), 0.0)

    def test_expiry_and_denial_never_execute(self):
        request = self.request()
        with patch("common.service_tools.privilege_broker.time.time", return_value=request["expires"] + 1):
            self.assertEqual(self.broker.status(request["id"])["state"], "expired")
        request = self.request()
        self.broker.decide(request["id"], request["digest"], False, "operator")
        self.assertFalse(self.broker.execute_next())
        self.runner.assert_not_called()

    def test_registered_allow_rule_skips_prompt_but_is_audited(self):
        self.policy["services"]["demo.service"] = "allow"
        request = self.request()
        self.assertEqual(request["state"], "approved")
        self.assertEqual(request["actor"], "administrator-policy")
        self.broker.execute_next()
        self.runner.assert_called_once()

    def test_restart_marks_inflight_uncertain_without_retry(self):
        request = self.request()
        with self.broker.db:
            self.broker._transition(request["id"], "executing", "operator")
        self.broker.db.close()
        self.broker = Broker(self.path, lambda: self.policy, self.runner)
        self.assertEqual(self.broker.status(request["id"])["state"], "uncertain")
        self.assertFalse(self.broker.execute_next())

    def test_restart_expires_unclaimed_requests_and_keeps_success_without_replay(self):
        succeeded = self.request()
        self.broker.decide(succeeded["id"], succeeded["digest"], True, "operator")
        self.assertTrue(self.broker.execute_next())
        self.runner.assert_called_once_with(succeeded["plan"])
        pending = self.request()
        approved = self.request()
        self.broker.decide(approved["id"], approved["digest"], True, "operator")
        self.broker.db.close()
        self.broker = Broker(self.path, lambda: self.policy, self.runner)
        for request in (pending, approved):
            with self.subTest(previous=request["id"]):
                self.assertEqual(self.broker.status(request["id"])["state"], "expired")
                with self.assertRaisesRegex(ValueError, "no longer pending"):
                    self.broker.decide(request["id"], request["digest"], True, "operator")
        self.assertEqual(self.broker.status(succeeded["id"])["state"], "succeeded")
        self.assertFalse(self.broker.execute_next())
        self.runner.assert_called_once()

    def test_approved_request_expires_at_deadline_before_execution(self):
        with patch("common.service_tools.privilege_broker.time.time", return_value=10000):
            request = self.request()
            self.broker.decide(request["id"], request["digest"], True, "operator")
        with patch("common.service_tools.privilege_broker.time.time", return_value=request["expires"]):
            self.assertFalse(self.broker.execute_next())
            self.assertEqual(self.broker.status(request["id"])["state"], "expired")
        self.runner.assert_not_called()

    def test_claim_is_committed_before_execution(self):
        request = self.request()
        self.broker.decide(request["id"], request["digest"], True, "operator")
        def inspect(plan):
            with closing(sqlite3.connect(self.path)) as db:
                self.assertEqual(db.execute("SELECT state FROM requests").fetchone()[0], "executing")
            return ExecutionResult("succeeded", exit_code=0)
        self.broker.runner = inspect
        self.broker.execute_next()

    def test_concurrent_decisions_only_one_succeeds(self):
        request = self.request()
        outcomes = []
        def decide():
            try:
                self.broker.decide(request["id"], request["digest"], True, "operator")
                outcomes.append(True)
            except ValueError:
                outcomes.append(False)
        threads = [threading.Thread(target=decide) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(outcomes.count(True), 1)

    def test_quota_survives_reopening_database(self):
        for _ in range(30):
            request = self.request()
            self.broker.decide(request["id"], request["digest"], False, "operator")
        self.broker.db.close()
        self.broker = Broker(self.path, lambda: self.policy, self.runner)
        with self.assertRaisesRegex(ValueError, "quota"):
            self.request()

    def test_invalid_policy_cannot_execute_previously_approved_request(self):
        request = self.request()
        self.broker.decide(request["id"], request["digest"], True, "operator")
        self.broker.policy_loader = Mock(side_effect=ValueError("Invalid policy"))
        self.broker.execute_next()
        self.runner.assert_not_called()

    @patch("common.service_tools.privilege_broker.subprocess.run")
    def test_runner_uses_fixed_argv_and_no_caller_environment(self, run):
        run.return_value.returncode = 0
        plan = operation_plan(self.policy, 1000, "service.restart", {"unit": "demo.service"})
        self.assertEqual(execute(plan), ExecutionResult("succeeded", exit_code=0))
        self.assertEqual(run.call_args.args[0], ["/usr/bin/systemctl", "--no-ask-password", "restart", "--", "demo.service"])
        self.assertNotIn("shell", run.call_args.kwargs)
        self.assertEqual(run.call_args.kwargs["cwd"], "/")

    def test_execution_failure_metadata_survives_reopening_without_output(self):
        request = self.request()
        self.runner.return_value = ExecutionResult("failed", exit_code=7, failure="nonzero_exit")
        self.broker.decide(request["id"], request["digest"], True, "operator")
        self.broker.execute_next()
        self.broker.db.close()
        self.broker = Broker(self.path, lambda: self.policy, self.runner)
        result = self.broker.status(request["id"])
        self.assertEqual(result["execution"], {"state": "failed", "exit_code": 7, "failure": "nonzero_exit"})
        self.assertFalse(self.broker.execute_next())
        self.runner.assert_called_once()

    def test_old_database_migration_preserves_requests_and_audit(self):
        request = self.request()
        self.broker.decide(request["id"], request["digest"], False, "operator")
        self.broker.db.close()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("ALTER TABLE requests DROP COLUMN execution")
        self.broker = Broker(self.path, lambda: self.policy, self.runner)
        self.assertEqual(self.broker.status(request["id"])["state"], "denied")
        self.assertIsNone(self.broker.status(request["id"])["execution"])
        self.assertEqual(self.broker.db.execute("SELECT count(*) FROM events").fetchone()[0], 2)

    def test_day_review_window_accepts_an_overnight_human_decision(self):
        self.policy["ttl_seconds"] = DEFAULT_REQUEST_TTL_SECONDS
        with patch("common.service_tools.privilege_broker.time.time", return_value=10000):
            request = self.request()
        self.assertEqual(request["expires"] - request["created"], 86400)
        with patch("common.service_tools.privilege_broker.time.time", return_value=70000):
            self.broker.decide(request["id"], request["digest"], True, "operator")
            self.broker.execute_next()
        self.runner.assert_called_once()

    def test_requested_budgets_are_reviewed_and_bounded_by_policy(self):
        self.policy.update(max_review_seconds=86400, max_runtime_seconds=120)
        arguments = {"argv": ["/usr/bin/true"], "runtime_seconds": 90}
        request = self.broker.request(1000, "command.run", arguments, "test", review_seconds=7200)
        self.assertEqual(request["expires"] - request["created"], 7200)
        self.assertEqual(request["plan"]["runtime_seconds"], 90)
        self.assertIn("90 seconds", request["plan"]["effect"])
        for review, runtime in ((90000, 90), (29, 90), (300, 121), (300, False)):
            with self.assertRaises(ValueError):
                self.broker.request(1000, "command.run", {**arguments, "runtime_seconds": runtime},
                                    "test", review_seconds=review)


class PolicyTests(unittest.TestCase):
    def test_strict_policy(self):
        self.assertEqual(validate_policy(policy()), policy())
        for key, value in (("version", True), ("requester_uid", 0), ("ttl_seconds", MAX_REQUEST_TTL_SECONDS + 1),
                           ("ttl_seconds", True), ("ttl_seconds", 29),
                           ("origin", "ftp://vm.example:9444"), ("origin", "https://vm.example:9444/path"),
                           ("services", {"*.service": "allow"}), ("reboot", "allow")):
            candidate = policy()
            candidate[key] = value
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                validate_policy(candidate)

    def test_panel_origins_and_dedicated_service_accounts_are_supported(self):
        for origin in ("http://vm.example:80", "https://vm.example:443", "https://[2001:db8::1]:443"):
            with self.subTest(origin=origin):
                candidate = {**policy(), "origin": origin, "requester_uid": 997}
                self.assertEqual(validate_policy(candidate), candidate)

    def test_administrator_can_select_the_full_supported_review_window(self):
        for ttl in (30, 300, 3600, MAX_REQUEST_TTL_SECONDS):
            candidate = policy()
            candidate["ttl_seconds"] = ttl
            self.assertEqual(validate_policy(candidate)["ttl_seconds"], ttl)


class ClientTests(unittest.TestCase):
    def arguments(self, action, *options):
        parser = argparse.ArgumentParser()
        add_privilege_parser(parser.add_subparsers(dest="command"))
        return parser.parse_args(["privilege", action, *(options or ("a" * 32,)), "--json"])

    @patch("lib.privilege_client.exchange")
    def test_script_request_copies_exact_file_and_sharing_into_plan_input(self, exchange):
        exchange.return_value = {"id": "a" * 32, "state": "pending"}
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            path = os.path.join(directory, "check.sh")
            script = "printf '%s\\n' 'archive checked'\n"
            with open(path, "w", encoding="utf-8") as stream:
                stream.write(script)
            args = self.arguments("request", "script.run", "--script-file", path, "--interpreter", "/bin/sh",
                                  "--reason", "Check archive", "--runtime", "1h", "--share-output")
            self.assertEqual(run_privilege_command(args), 0)
        exchange.assert_called_once_with({"action": "request", "operation": "script.run", "reason": "Check archive",
                                          "parameters": {"script": script, "interpreter": "/bin/sh",
                                                         "runtime_seconds": 3600, "output": "requester"}})

    @patch("lib.privilege_client.exchange")
    def test_cancel_dispatch_and_already_closed_exit_status(self, exchange):
        for state in ("cancelled", "expired", "denied", "invalidated"):
            exchange.return_value = {"id": "a" * 32, "state": state}
            with self.subTest(state=state), redirect_stdout(output := io.StringIO()):
                self.assertEqual(run_privilege_command(self.arguments("cancel")), 0)
            self.assertEqual(json.loads(output.getvalue())["state"], state)
            exchange.assert_called_with({"action": "cancel", "id": "a" * 32})

    @patch("lib.privilege_client.exchange")
    @patch("lib.privilege_client.time.sleep")
    def test_wait_stops_on_cancellation_with_an_unsuccessful_result(self, sleep, exchange):
        exchange.return_value = {"id": "a" * 32, "state": "cancelled"}
        with redirect_stdout(io.StringIO()):
            self.assertEqual(run_privilege_command(self.arguments("wait")), 1)
        sleep.assert_not_called()
        exchange.assert_called_once_with({"action": "status", "id": "a" * 32}, timeout=5)

    @patch("lib.privilege_client.exchange")
    def test_wait_supports_hour_default_and_longer_administrator_windows(self, exchange):
        args = self.arguments("wait")
        self.assertEqual(args.timeout, 86400)
        args.timeout = MAX_REQUEST_TTL_SECONDS
        exchange.return_value = {"id": "a" * 32, "state": "succeeded"}
        with redirect_stdout(io.StringIO()):
            self.assertEqual(run_privilege_command(args), 0)

    @patch("lib.privilege_client.exchange")
    def test_wait_for_decision_and_nonmutating_local_timeout(self, exchange):
        args = self.arguments("wait")
        args.timeout = 0
        args.until = "decision"
        for state, code in (("pending", 124), ("executing", 0), ("denied", 1)):
            exchange.return_value = {"id": args.request_id, "state": state}
            with redirect_stdout(output := io.StringIO()):
                self.assertEqual(run_privilege_command(args), code)
            self.assertEqual(json.loads(output.getvalue())["id"], args.request_id)
            exchange.assert_called_with({"action": "status", "id": args.request_id})

    @patch("lib.privilege_client.time.sleep")
    @patch("lib.privilege_client.exchange")
    def test_wait_retains_request_during_transient_broker_failure(self, exchange, sleep):
        args = self.arguments("wait")
        args.until = "decision"
        exchange.side_effect = [PrivilegeBrokerUnavailable("restarting"), ConnectionResetError(),
                                {"id": args.request_id, "state": "awaiting_controller"}]
        with redirect_stdout(output := io.StringIO()):
            self.assertEqual(run_privilege_command(args), 0)
        self.assertEqual(json.loads(output.getvalue())["state"], "awaiting_controller")
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2])

    @patch("lib.privilege_client.time.monotonic", side_effect=[10, 10, 11, 12, 13])
    @patch("lib.privilege_client.time.sleep")
    @patch("lib.privilege_client.exchange", side_effect=TimeoutError)
    def test_wait_timeout_during_broker_outage_retains_id(self, exchange, sleep, _clock):
        args = self.arguments("wait")
        args.timeout = 3
        with redirect_stdout(output := io.StringIO()):
            self.assertEqual(run_privilege_command(args), 124)
        self.assertEqual(json.loads(output.getvalue())["id"], args.request_id)
        self.assertEqual(json.loads(output.getvalue())["state"], "unknown")
        self.assertEqual([call.kwargs["timeout"] for call in exchange.call_args_list], [3, 1])
        sleep.assert_called_once_with(1)

    @patch("lib.privilege_client.time.monotonic", return_value=0)
    @patch("lib.privilege_client.time.sleep")
    @patch("lib.privilege_client.exchange")
    def test_log_follow_retries_disconnect_before_and_after_reading_output(self, exchange, sleep, _clock):
        args = self.arguments("logs", "a" * 32, "--follow", "--tail")
        first = {"id": args.request_id, "state": "running", "offset": 4, "next_offset": 7, "size": 10,
                 "data": "abc", "truncated": False, "incomplete": False, "summary": None,
                 "complete": False, "available": True}
        last = {**first, "state": "succeeded", "offset": 7, "next_offset": 10, "data": "def", "complete": True}
        exchange.side_effect = [ConnectionResetError(), first, PrivilegeBrokerUnavailable("restarting"), last]
        with redirect_stdout(output := io.StringIO()):
            self.assertEqual(run_privilege_command(args), 0)
        result = json.loads(output.getvalue())
        self.assertEqual((result["offset"], result["next_offset"], result["data"]), (4, 10, "abcdef"))
        self.assertEqual([call.args[0]["offset"] for call in exchange.call_args_list], [None, None, 7, 7])
        self.assertEqual(sleep.call_count, 2)

    @patch("lib.privilege_client.time.monotonic", side_effect=[10, 10, 11, 13, 13])
    @patch("lib.privilege_client.time.sleep")
    @patch("lib.privilege_client.exchange")
    def test_log_follow_timeout_retains_partial_output_and_resume_position(self, exchange, _sleep, _clock):
        args = self.arguments("logs", "a" * 32, "--follow", "--offset", "20", "--timeout", "3")
        exchange.side_effect = [
            {"id": args.request_id, "state": "running", "offset": 20, "next_offset": 23, "size": 30,
             "data": "abc", "truncated": False, "incomplete": False, "summary": None,
             "complete": False, "available": True},
            TimeoutError(),
        ]
        with redirect_stdout(output := io.StringIO()):
            self.assertEqual(run_privilege_command(args), 124)
        result = json.loads(output.getvalue())
        self.assertEqual((result["id"], result["state"], result["next_offset"], result["data"]),
                         (args.request_id, "running", 23, "abc"))
        self.assertEqual([call.kwargs["timeout"] for call in exchange.call_args_list], [3, 2])


class SocketClientTests(unittest.TestCase):
    def exchange_response(self, response, message):
        class ResponseHandler(socketserver.StreamRequestHandler):
            def handle(self):
                self.rfile.readline(MAX_MESSAGE + 1)
                self.wfile.write(response)

        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "broker.sock")
            server = socketserver.UnixStreamServer(path, ResponseHandler)
            server.timeout = 3
            worker = threading.Thread(target=server.handle_request)
            worker.start()
            try:
                return privilege_client.exchange(message, path)
            finally:
                worker.join(4)
                server.server_close()

    def test_actual_socket_response_distinguishes_rejection_from_unknown(self):
        message = {"action": "request", "operation": "service.restart",
                   "parameters": {"unit": "demo.service"}, "reason": "test"}
        rejected = {"ok": False, "code": "request_rejected", "error": "Operation is not registered in administrator policy"}
        with self.assertRaises(PrivilegeRequestRejected) as result:
            self.exchange_response((canonical(rejected) + "\n").encode(), message)
        self.assertEqual(str(result.exception), rejected["error"])

        legacy = {"ok": False, "error": "Broker rejected the request or could not persist it; inspect request status before retrying"}
        with self.assertRaises(PrivilegeRequestUnconfirmed) as result:
            self.exchange_response((canonical(legacy) + "\n").encode(), message)
        self.assertIn(legacy["error"], str(result.exception))
        with self.assertRaisesRegex(PrivilegeRequestUnconfirmed, "rerun setup"):
            self.exchange_response((canonical(legacy) + "\n").encode(), {"action": "secrets", "call": "find", "arguments": {}})

        for malformed in (b"not-json\n", b"[]\n", b'{"ok":true}\n',
                          b'{"ok":false,"code":"request_rejected"}\n'):
            with self.subTest(response=malformed), self.assertRaises(PrivilegeRequestUnconfirmed):
                self.exchange_response(malformed, message)

    def test_successful_new_request_requires_a_valid_returned_id(self):
        message = {"action": "request", "operation": "service.restart",
                   "parameters": {"unit": "demo.service"}, "reason": "test"}
        request_id = "a" * 32
        self.assertTrue(ID_PATTERN.fullmatch(request_id))
        result = {"id": request_id, "state": "pending"}
        self.assertEqual(
            self.exchange_response((canonical({"ok": True, "result": result}) + "\n").encode(), message),
            result,
        )
        for invalid in ({"state": "pending"}, {"id": "g" * 32, "state": "pending"},
                        {"id": "a" * 31, "state": "pending"}):
            with self.subTest(result=invalid), self.assertRaises(PrivilegeRequestUnconfirmed):
                self.exchange_response((canonical({"ok": True, "result": invalid}) + "\n").encode(), message)

    def test_existing_request_success_requires_the_exact_valid_id(self):
        request_id = "a" * 32
        cases = {
            "status": {"action": "status", "id": request_id},
            "cancel": {"action": "cancel", "id": request_id},
            "decide": {"action": "decide", "id": request_id, "digest": "b" * 64,
                       "approve": True, "actor": "operator"},
        }
        for action, message in cases.items():
            with self.subTest(action=action):
                matching = {"id": request_id, "state": "succeeded"}
                self.assertEqual(
                    self.exchange_response(
                        (canonical({"ok": True, "result": matching}) + "\n").encode(), message
                    ),
                    matching,
                )
                for invalid in (
                    {"state": "succeeded"},
                    {"id": "c" * 32, "state": "succeeded"},
                    {"id": "malformed", "state": "succeeded"},
                ):
                    with self.subTest(result=invalid), self.assertRaises(PrivilegeRequestUnconfirmed):
                        self.exchange_response(
                            (canonical({"ok": True, "result": invalid}) + "\n").encode(), message
                        )

    def test_list_and_admin_status_keep_their_result_contracts(self):
        for message, result in (({"action": "list"}, {"requests": []}),
                                ({"action": "admin-status"}, {"unit_state": "active"})):
            with self.subTest(action=message["action"]):
                response = {"ok": True, "result": result}
                self.assertEqual(
                    self.exchange_response((canonical(response) + "\n").encode(), message), result
                )

    def test_rejection_marker_for_another_action_is_not_definitive(self):
        response = {"ok": False, "code": "request_rejected", "error": "Request unavailable"}
        with self.assertRaises(PrivilegeRequestUnconfirmed):
            self.exchange_response((canonical(response) + "\n").encode(), {"action": "status", "id": "a" * 32})

    def test_socket_connect_failure_is_distinguished_before_send(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(PrivilegeBrokerUnavailable):
                privilege_client.exchange({"action": "request"}, os.path.join(directory, "missing.sock"))

    def test_incomplete_log_reply_is_a_retryable_disconnect(self):
        reply = b'{"ok":true,"result":'
        with self.assertRaises(ConnectionResetError):
            self.exchange_response(reply, {"action": "log", "id": "a" * 32, "offset": 17})
        with self.assertRaises(PrivilegeRequestUnconfirmed):
            self.exchange_response(reply, {"action": "stop", "id": "a" * 32})


class TransportTests(unittest.TestCase):
    def invoke(self, uid, payload, *, approval=False):
        handler = object.__new__(Handler)
        handler.request = Mock()
        handler.request.getsockopt.return_value = struct.pack("3i", 123, uid, 1000)
        handler.server = Mock(allowed_uid=1000, approval=approval)
        handler.server.broker.dispatch.return_value = {"state": "pending"}
        handler.rfile = io.BytesIO(payload)
        handler.wfile = io.BytesIO()
        handler.handle()
        return json.loads(handler.wfile.getvalue()), handler.server.broker.dispatch

    def invoke_broker(self, broker, payload):
        handler = object.__new__(Handler)
        handler.request = Mock()
        handler.request.getsockopt.return_value = struct.pack("3i", 123, 1000, 1000)
        handler.server = SimpleNamespace(allowed_uid=1000, approval=False, broker=broker)
        handler.rfile = io.BytesIO(payload)
        handler.wfile = io.BytesIO()
        handler.handle()
        return json.loads(handler.wfile.getvalue())

    def test_handler_marks_only_preinsert_rejection_as_definitive(self):
        request = {"action": "request", "operation": "service.restart",
                   "parameters": {"unit": "demo.service"}, "reason": "test"}
        with tempfile.TemporaryDirectory() as directory:
            denied_policy = policy()
            denied_policy["services"] = {"other.service": "approve"}
            broker = Broker(os.path.join(directory, "denied.db"), lambda: denied_policy, Mock())
            try:
                response = self.invoke_broker(broker, (canonical(request) + "\n").encode())
                self.assertEqual(response["ok"], False)
                self.assertEqual(response["code"], "request_rejected")
                self.assertIn("Operation is not registered", response["error"])
                self.assertEqual(broker.db.execute("SELECT count(*) FROM requests").fetchone()[0], 0)
            finally:
                broker.db.close()

        with tempfile.TemporaryDirectory() as directory:
            allowed_policy = policy()
            allowed_policy["services"]["demo.service"] = "allow"
            broker = Broker(os.path.join(directory, "accepted.db"), lambda: allowed_policy, Mock())

            def persist_then_fail(message, uid, *, approval=False, holder=None):
                broker.dispatch(message, uid, approval=approval)
                raise sqlite3.OperationalError("response interrupted after persistence")

            try:
                response = self.invoke_broker(SimpleNamespace(dispatch=persist_then_fail),
                                              (canonical(request) + "\n").encode())
                self.assertEqual(response["ok"], False)
                self.assertNotIn("code", response)
                self.assertIn("inspect request status before retrying", response["error"])
                self.assertEqual(broker.db.execute("SELECT count(*) FROM requests").fetchone()[0], 1)
            finally:
                broker.db.close()

    def test_kernel_uid_controls_access_before_dispatch(self):
        response, dispatch = self.invoke(1001, b'{"action":"status"}\n')
        self.assertFalse(response["ok"])
        dispatch.assert_not_called()

    def test_message_cannot_select_approval_interface(self):
        message = {"action": "request", "operation": "system.reboot", "parameters": {},
                   "reason": "test", "approval": True, "uid": 0}
        response, dispatch = self.invoke(1000, (canonical(message) + "\n").encode())
        self.assertTrue(response["ok"])
        dispatch.assert_called_once_with(message, 1000, approval=False, holder=ANY)
        # The strict dispatcher independently rejects these extra fields.
        with tempfile.TemporaryDirectory() as directory:
            broker = Broker(directory + "/state.db", policy, Mock())
            try:
                with self.assertRaises(PermissionError):
                    broker.dispatch(message, 1000)
            finally:
                broker.db.close()

    def test_oversize_unterminated_and_malformed_frames_never_dispatch(self):
        for payload in (b"x" * (MAX_MESSAGE + 1), b"{}", b"{bad}\n"):
            with self.subTest(size=len(payload)):
                response, dispatch = self.invoke(1000, payload)
                self.assertFalse(response["ok"])
                dispatch.assert_not_called()
