#!/usr/bin/env python3
"""Local privilege broker. Only the separate approval identity can decide requests."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict
import errno
import fcntl
import json
import os
import pwd
import secrets
import signal
import socket
import socketserver
import sqlite3
import struct
import subprocess
import sys
import threading
import time
from typing import TYPE_CHECKING
import unicodedata

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, "/opt/basaltwater")

from lib.privilege_policy import (
    APPROVAL_SOCKET, DATABASE_PATH, ID_PATTERN, MAX_MESSAGE,
    REQUEST_SOCKET, WEB_USER, canonical, digest, load_policy, operation_plan, protected_path,
)
from lib.admin_actions import ADMIN_ACTIONS, ADMIN_HELPER
from lib.data_actions import DATA_HELPER
from lib.lazy_imports import lazy_names
from lib.samba_accounts import PASSWORD_ACTIONS, SAMBA_ACCOUNT_HELPER
from lib.samba_shares import SHARE_HELPER, share_label, share_name
from lib.storage_routines import ROUTINE_HELPER
from lib.privilege_execution import (
    COMMAND_HELPER, ENVIRONMENT, JOB_OPERATIONS, MAX_REQUEST_PAGE, MAX_RUNNING_JOBS, REQUESTS_PER_PAGE,
    STOP_GRACE_SECONDS, ExecutionResult,
    command_executor_argv, sanitize_log_text, validate_runtime,
)
from lib.privilege_escalation import root_path
from lib.privilege_jobs import JobStore, utf8_prefix
from lib.process_holder import Holder, identify, running_keys
from lib.secret_store import SecretError, SecretStore, UseLog
from common.service_tools.privilege_secrets import OPERATIONS as SECRET_OPERATIONS, LeaseRunner, SecretService

if TYPE_CHECKING:
    from common.service_tools.admin_job import availability as admin_availability, job_status
    from common.service_tools.data_job import job_status as data_job_status, stage_data_job
    from lib.headscale import portal as headscale_portal
    from smb.password_staging import discard_password, prune_passwords, require_password, stage_password
    from smb.share_job import job_status as share_job_status, stage_share_job
    from sync.routine_job import job_status as routine_job_status, stage_routine_job

__getattr__, _lazy = lazy_names(globals(), {
    "admin_availability": ("common.service_tools.admin_job", "availability"),
    "job_status": ("common.service_tools.admin_job", "job_status"),
    "data_job_status": ("common.service_tools.data_job", "job_status"),
    "stage_data_job": ("common.service_tools.data_job", "stage_data_job"),
    "headscale_portal": ("lib.headscale.portal", None),
    "discard_password": ("smb.password_staging", "discard_password"),
    "prune_passwords": ("smb.password_staging", "prune_passwords"),
    "require_password": ("smb.password_staging", "require_password"),
    "stage_password": ("smb.password_staging", "stage_password"),
    "share_job_status": ("smb.share_job", "job_status"),
    "stage_share_job": ("smb.share_job", "stage_share_job"),
    "routine_job_status": ("sync.routine_job", "job_status"),
    "stage_routine_job": ("sync.routine_job", "stage_routine_job"),
})


ACTIVE_STATES = ("pending", "approved", "awaiting_controller", "saving", "ready", "executing", "running", "stopping")
_REVIEW_ORDER = f"CASE WHEN state IN ({','.join(repr(state) for state in ACTIVE_STATES)}) THEN 0 ELSE 1 END, created DESC"
_JOB_SQL = ",".join(repr(operation) for operation in sorted(JOB_OPERATIONS))
# Keep tracking jobs past their expected finish, and surface the delayed result.
JOB_RESULT_GRACE_SECONDS = 600
JOB_LAUNCH_GRACE_SECONDS = 30
JOB_UNIT_CHECK_SECONDS = 10
LOG_CHUNK_BYTES = 8192
_SECRET_SQL = ",".join(repr(operation) for operation in sorted(SECRET_OPERATIONS))
# Secret requests settle into the use log, so the shared database need not keep them.
SECRET_REQUEST_RETENTION_SECONDS = 90 * 86400
SO_PEERPIDFD = 77


class BrokerRequestRejected(ValueError):
    """A request failed validation before its durable acceptance began."""


class BrokerPermissionRejected(PermissionError):
    """A request failed authorization before its durable acceptance began."""


def execute(plan: dict) -> ExecutionResult:
    """Execute claimed actions; only approved command argv crosses the helper boundary."""
    if plan["operation"] in JOB_OPERATIONS:
        # Commands and scripts run only as supervised jobs (Broker.jobs).
        return ExecutionResult("failed", failure="executor_unavailable")
    try:
        if plan["operation"] == "admin.run":
            protected_path(ADMIN_HELPER)
            if plan["parameters"]["action"] in _lazy("admin_availability")():
                return ExecutionResult("failed", failure="action_unavailable")
        if plan["operation"] == "data.run":
            protected_path(DATA_HELPER)
            status = _lazy("data_job_status")()
            if (not status["available"] or status.get("blocked") is not False or status["unit_state"] not in {"inactive", "failed"}
                    or _lazy("routine_job_status")().get("unit_state") in {"active", "activating", "deactivating"}):
                return ExecutionResult("failed", failure="action_unavailable")
            _lazy("stage_data_job")(plan["parameters"])
        if plan["operation"] == "data.routine":
            protected_path(ROUTINE_HELPER)
            status = _lazy("routine_job_status")()
            if (not status["available"] or status["blocked"] or status["unit_state"] not in {"inactive", "failed"}
                    or _lazy("data_job_status")().get("unit_state") in {"active", "activating", "deactivating"}):
                return ExecutionResult("failed", failure="action_unavailable")
            _lazy("stage_routine_job")(plan["parameters"])
        if plan["operation"] == "samba.account":
            protected_path(SAMBA_ACCOUNT_HELPER)
        if plan["operation"] == "samba.shares":
            protected_path(SHARE_HELPER)
            status = _lazy("share_job_status")()
            if not status["available"] or status["blocked"] or status["unit_state"] not in {"inactive", "failed"}:
                return ExecutionResult("failed", failure="action_unavailable")
            _lazy("stage_share_job")(plan["parameters"])
        command = plan["operation"] == "software.install"
        if command:
            protected_path(COMMAND_HELPER)
            runtime = validate_runtime(plan.get("runtime_seconds", 60))
            payload = {"argv": plan["argv"], "runtime_seconds": runtime}
        result = subprocess.run(
            command_executor_argv(runtime) if command else plan["argv"],
            **({"input": canonical(payload).encode()} if command else {"stdin": subprocess.DEVNULL}),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, cwd="/", env=ENVIRONMENT, close_fds=True,
            timeout=runtime + 20 if command else 60, check=False,
        )
    except subprocess.TimeoutExpired:
        # systemd may still have a job after its client is killed.
        return ExecutionResult("uncertain", failure="wait_timeout")
    except (OSError, ValueError, RuntimeError):
        return ExecutionResult("failed", failure="executor_unavailable")
    if result.returncode < 0:
        return ExecutionResult("uncertain", exit_code=result.returncode, failure="executor_signal")
    if result.returncode:
        return ExecutionResult("failed", exit_code=result.returncode, failure="nonzero_exit")
    dispatched = plan["operation"] in {"system.reboot", "data.run", "data.routine", "samba.shares"} or (
        plan["operation"] == "admin.run" and plan["parameters"]["action"] != "cancel-shutdown"
    )
    return ExecutionResult("dispatched" if dispatched else "succeeded", exit_code=0)


class Broker:
    """A durable one-shot authorization state machine.

    Fixed actions run one at a time. Commands and scripts start as supervised
    jobs that continue independently; the broker polls their recorded result.
    """

    def __init__(self, database: str, policy_loader=load_policy, runner=execute, jobs: JobStore | None = None,
                 secret_service: Callable[[Broker], SecretService] | None = None):
        self.policy_loader = policy_loader
        self.runner = runner
        self.jobs = JobStore(os.path.join(os.path.dirname(database), "jobs")) if jobs is None else jobs
        self._unit_checks: dict[str, float] = {}
        self._work_event = threading.Event()
        self._monitor_event = threading.Event()
        self.lock = threading.RLock()
        self.secrets = secret_service(self) if secret_service else None
        self.registrations = _lazy("headscale_portal").TransientRegistrations()
        self.db = sqlite3.connect(database, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA max_page_count=16384")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS requests (
                id TEXT PRIMARY KEY, uid INTEGER NOT NULL, created REAL NOT NULL,
                expires REAL NOT NULL, plan TEXT NOT NULL, digest TEXT NOT NULL,
                reason TEXT NOT NULL, state TEXT NOT NULL, actor TEXT
            );
            CREATE TABLE IF NOT EXISTS events (
                sequence INTEGER PRIMARY KEY, at REAL NOT NULL,
                request_id TEXT NOT NULL, state TEXT NOT NULL, actor TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_requests_state_created ON requests(state, created);
            CREATE INDEX IF NOT EXISTS idx_requests_state_expires ON requests(state, expires);
            CREATE INDEX IF NOT EXISTS idx_requests_uid_created ON requests(uid, created);
            CREATE INDEX IF NOT EXISTS idx_events_request_id ON events(request_id);
        """)
        if "execution" not in {row["name"] for row in self.db.execute("PRAGMA table_info(requests)")}:
            self.db.execute("ALTER TABLE requests ADD COLUMN execution TEXT")
        with self.db:
            for row in self.db.execute(
                "SELECT id,state,plan FROM requests WHERE state IN ('pending','approved','awaiting_controller','executing')"
            ).fetchall():
                plan = json.loads(row["plan"])
                if row["state"] == "executing" and plan["operation"] in JOB_OPERATIONS:
                    # A job unit may have started; keep polling for its result.
                    execution = self._unconfirmed_job(row["id"], plan)
                    self.db.execute("UPDATE requests SET execution=? WHERE id=?", (canonical(execution), row["id"]))
                    self._transition(row["id"], "running", "restart")
                    continue
                self._transition(row["id"], "uncertain" if row["state"] == "executing" else "expired", "restart")
            # Running and stopping jobs survive a broker restart.

    def _transition(self, request_id: str, state: str, actor: str) -> None:
        self.db.execute("UPDATE requests SET state=?,actor=? WHERE id=?", (state, actor, request_id))
        self.db.execute("INSERT INTO events(at,request_id,state,actor) VALUES(?,?,?,?)",
                        (time.time(), request_id, state, actor))
        if state in {"pending", "approved", "ready", "awaiting_controller"}:
            self._work_event.set()
        elif state in {"running", "stopping"}:
            self._monitor_event.set()
        if state in {"cancelled", "denied", "expired", "invalidated", "succeeded", "failed", "uncertain"}:
            row = self.db.execute("SELECT plan FROM requests WHERE id=?", (request_id,)).fetchone()
            plan = json.loads(row["plan"])
            if plan["operation"] == "headscale.admin" and plan["parameters"]["action"] == "register":
                self.registrations.discard(plan["parameters"]["token"])
            if plan["operation"] == "samba.account" and plan["parameters"]["action"] in PASSWORD_ACTIONS:
                try:
                    _lazy("discard_password")(plan["parameters"]["job_id"])
                except (OSError, ValueError, subprocess.SubprocessError):
                    # Expiry and runtime-directory removal remain independent
                    # cleanup paths. Never log the payload or obscure the outcome.
                    print("Samba password staging cleanup unavailable", file=sys.stderr)

    def _expire(self) -> None:
        for row in self.db.execute(
            "SELECT id FROM requests WHERE state IN ('pending','approved','awaiting_controller') AND expires<=?", (time.time(),)
        ).fetchall():
            self._transition(row["id"], "expired", "expiry")

    def _get(self, request_id: str) -> dict:
        if not isinstance(request_id, str) or not ID_PATTERN.fullmatch(request_id):
            raise ValueError("Invalid request ID")
        row = self.db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
        if row is None:
            raise ValueError("Request unavailable")
        result = dict(row)
        result["plan"] = json.loads(result["plan"])
        result["execution"] = json.loads(result["execution"]) if result["execution"] else None
        if result["plan"]["operation"] == "software.install":
            result["saved_for_rebuild"] = bool(self.db.execute(
                "SELECT 1 FROM events WHERE request_id=? AND state='ready' LIMIT 1", (request_id,)
            ).fetchone())
            result["applied"] = result["state"] == "succeeded"
        return result

    def request(self, uid: int, operation: str, parameters: dict, reason: str, *, review_seconds: int | None = None) -> dict:
        if operation == "headscale.admin":
            reason = "Administrator requested Headscale action"
        if not isinstance(reason, str) or len(reason) > 1000 or any(unicodedata.category(c).startswith("C") for c in reason):
            raise BrokerRequestRejected("Reason must be a single line of at most 1000 characters")
        with self.lock, self.db:
            self._expire()
            try:
                policy = self.policy_loader()
                if uid != policy["requester_uid"]:
                    raise PermissionError("Account is not authorized to request privileges")
                # Check durable admission limits before invoking a package planner.
                # Secret requests are counted apart, so neither kind blocks the other.
                same_kind = f"json_extract(plan,'$.operation') {'' if operation in SECRET_OPERATIONS else 'NOT '}IN ({_SECRET_SQL})"
                count = self.db.execute(f"SELECT count(*) FROM requests WHERE uid=? AND created>? AND {same_kind}",
                                        (uid, time.time() - 3600)).fetchone()[0]
                pending = self.db.execute("SELECT count(*) FROM requests WHERE state IN ('pending','approved','awaiting_controller','saving','ready') "
                                          f"AND {same_kind}").fetchone()[0]
                if count >= 30 or pending >= 8:
                    raise ValueError("Request quota reached; wait before submitting more requests")
                ttl = policy["ttl_seconds"] if review_seconds is None else review_seconds
                if type(ttl) is not int or not 30 <= ttl <= policy.get("max_review_seconds", policy["ttl_seconds"]):
                    raise ValueError("Requested review window exceeds policy or is shorter than 30 seconds")
                plan = self._plan(policy, uid, operation, parameters)
                if operation == "headscale.admin" and parameters["action"] == "register" and parameters["token"] not in self.registrations.entries:
                    raise ValueError("Registration input unavailable")
                if operation == "headscale.admin" and parameters["action"] == "register":
                    if self.db.execute("SELECT 1 FROM requests WHERE json_extract(plan,'$.parameters.token')=?",
                                       (parameters["token"],)).fetchone():
                        raise ValueError("Registration input already used")
                    ttl = min(ttl, _lazy("headscale_portal").TTL)
                if operation == "samba.account" and plan["parameters"]["action"] in PASSWORD_ACTIONS:
                    ttl = min(ttl, 3600)
                    if self.db.execute("SELECT 1 FROM requests WHERE json_extract(plan,'$.operation')='samba.account' AND json_extract(plan,'$.parameters.job_id')=? LIMIT 1",
                                       (plan["parameters"]["job_id"],)).fetchone():
                        raise ValueError("This password staging identity was already used")
                    _lazy("require_password")(plan["parameters"], uid)
                if operation in {"admin.run", "data.run", "data.routine", "samba.account", "samba.shares"}:
                    for row in self.db.execute("SELECT plan FROM requests WHERE state IN ('pending','approved','executing')"):
                        existing = json.loads(row["plan"])["operation"]
                        if (existing == operation or existing.startswith("samba.") and operation.startswith("samba.")
                                or existing.startswith("data.") and operation.startswith("data.")):
                            raise ValueError("An administration request is already outstanding; review or cancel it first")
                request_id = secrets.token_hex(16)
                now = time.time()
                fingerprint = digest({"id": request_id, "created": now, "expires": now + ttl, "plan": plan})
                preview = {"id": request_id, "uid": uid, "created": now, "expires": now + ttl,
                           "plan": plan, "digest": fingerprint, "reason": reason, "state": "pending",
                           "actor": f"uid:{uid}", "execution": None,
                           "review_url": policy["origin"] + "/requests/" + request_id}
                # A valid input can double in size because the review contains both
                # parameters and executable argv. Reserve space for outcome metadata.
                if len(canonical({"ok": True, "result": preview}).encode()) > MAX_MESSAGE - 512:
                    raise ValueError("Reviewed request exceeds the response size limit")
            except PermissionError as exc:
                # Keep the public permission-error contract for direct callers.
                raise BrokerPermissionRejected(str(exc)) from exc
            except ValueError as exc:
                # This scope ends before the first insert. Errors after it must
                # use the generic response because persistence may have happened.
                raise BrokerRequestRejected(str(exc)) from exc
            self.db.execute("INSERT INTO requests(id,uid,created,expires,plan,digest,reason,state,actor) VALUES(?,?,?,?,?,?,?,?,?)",
                            (request_id, uid, now, now + ttl, canonical(plan), fingerprint, reason, "pending", "requester"))
            self._transition(request_id, "pending", f"uid:{uid}")
            if plan["mode"] == "allow":
                self._transition(request_id, "approved", "administrator-policy")
            result = self._get(request_id)
            result["review_url"] = policy["origin"] + "/requests/" + request_id
            return result

    def _plan(self, policy: dict, uid: int, operation: str, parameters: dict) -> dict:
        if operation in SECRET_OPERATIONS and self.secrets is not None:
            return self.secrets.plan(policy, uid, operation, parameters)
        return operation_plan(policy, uid, operation, parameters)

    def _still_valid(self, request: dict) -> bool:
        """Rebuild an approved plan; a secret plan instead names the exact revisions it showed."""
        plan = request["plan"]
        try:
            policy = self.policy_loader()
            if plan["operation"] in SECRET_OPERATIONS:
                return self.secrets is not None and plan["policy_digest"] == digest(policy) and self.secrets.unchanged(plan)
            return plan == operation_plan(policy, request["uid"], plan["operation"], plan["parameters"])
        except (OSError, ValueError, subprocess.SubprocessError):
            return False

    def _unconfirmed_job(self, request_id: str, plan: dict) -> dict:
        now = time.time()
        return {"state": "running", "exit_code": None, "failure": None,
                "job": {"unit": self.jobs.unit(request_id), "runtime_seconds": plan["runtime_seconds"],
                        "output": plan["parameters"].get("output", "private"), "started": now,
                        "launch_unconfirmed_at": now}}

    @staticmethod
    def _result_overdue(job: dict) -> bool:
        started = job.get("started")
        return (isinstance(started, (int, float))
                and time.time() >= started + job["runtime_seconds"] + STOP_GRACE_SECONDS + JOB_RESULT_GRACE_SECONDS)

    def _visible_execution(self, request_id: str, state: str, plan: dict, execution: dict | None,
                           uid: int | None) -> dict | None:
        """Show a job's summary to approvers, and to its requester only when output is shared."""
        if plan["operation"] not in JOB_OPERATIONS or not isinstance(execution, dict) or not isinstance(execution.get("job"), dict):
            return execution
        job = execution["job"]
        active = state in {"running", "stopping"}
        if active and self._result_overdue(job):
            job["result_overdue"] = True
        if uid is not None and plan["parameters"].get("output", "private") != "requester":
            job["summary"] = None
            job["output_private"] = True
        elif active:
            job["summary"] = self.jobs.summary(request_id)
        return execution

    @staticmethod
    def _fit(result: dict) -> dict:
        """Shorten a job summary until the response fits one broker message."""
        job = result["execution"].get("job") if isinstance(result.get("execution"), dict) else None
        while (isinstance(job, dict) and job.get("summary")
               and len(canonical({"ok": True, "result": result}).encode()) > MAX_MESSAGE - 64):
            job["summary"] = job["summary"][len(job["summary"]) // 2 + 1:] or None
            job["summary_shortened"] = True
        return result

    def status(self, request_id: str, uid: int | None = None) -> dict:
        with self.lock, self.db:
            self._expire()
            result = self._get(request_id)
            if uid is not None and result["uid"] != uid:
                raise PermissionError("Request unavailable")
            result["execution"] = self._visible_execution(request_id, result["state"], result["plan"],
                                                          result["execution"], uid)
            return self._fit(result)

    def cancel(self, request_id: str, uid: int) -> dict:
        """Withdraw an owned request before the worker claims execution."""
        with self.lock, self.db:
            self._expire()
            row = self._get(request_id)
            if row["uid"] != uid:
                raise PermissionError("Request unavailable")
            if row["state"] in {"pending", "approved", "awaiting_controller"}:
                self._transition(request_id, "cancelled", f"uid:{uid}")
            elif row["state"] in {"running", "stopping"}:
                raise BrokerRequestRejected("The job is already running; stop it instead")
            elif row["state"] not in {"cancelled", "expired", "denied", "invalidated"}:
                raise BrokerRequestRejected("Execution was already claimed; cancellation cannot undo the action")
            return self._get(request_id)

    def stop(self, request_id: str, actor: str, uid: int | None = None) -> dict:
        """Ask a running job to stop. Its process group gets SIGTERM, then SIGKILL after a grace period."""
        if not isinstance(actor, str) or not actor or len(actor) > 128 or any(ord(c) < 32 for c in actor):
            raise ValueError("Invalid actor identity")
        with self.lock, self.db:
            self._expire()
            row = self._get(request_id)
            if uid is not None and row["uid"] != uid:
                raise PermissionError("Request unavailable")
            if row["state"] == "running":
                if not self.jobs.stop(request_id):
                    raise OSError("The job stop could not be confirmed")
                self._transition(request_id, "stopping", actor)
            elif row["state"] != "stopping":
                raise BrokerRequestRejected("Only a running job can be stopped"
                                            + ("; cancel it instead" if row["state"] in {"pending", "approved"} else ""))
        return self.status(request_id, uid)

    def log(self, request_id: str, offset: int | None, uid: int | None = None, *, end: int | None = None) -> dict:
        """Read a display-safe chunk. A null offset reads backward from end or the current file size."""
        if offset is not None and (type(offset) is not int or offset < 0 or offset >= 10**10):
            raise BrokerRequestRejected("Invalid log offset")
        if end is not None and (type(end) is not int or not (offset or 0) <= end < 10**10):
            raise BrokerRequestRejected("Invalid log end")
        with self.lock, self.db:
            self._expire()
            row = self._get(request_id)
            if uid is not None and row["uid"] != uid:
                raise PermissionError("Request unavailable")
            plan = row["plan"]
            if plan["operation"] not in JOB_OPERATIONS:
                raise BrokerRequestRejected("This request has no job output")
            if uid is not None and plan["parameters"].get("output", "private") != "requester":
                raise BrokerPermissionRejected("Output of this job is visible only on approval pages")
            state, execution = row["state"], row["execution"]
        job = execution.get("job", {}) if isinstance(execution, dict) else {}
        running = state in {"executing", "running", "stopping"}
        result = {"id": request_id, "state": state, "offset": offset or 0, "next_offset": offset or 0, "size": 0,
                  "data": "", "available": self.jobs.exists(request_id),
                  "truncated": bool(job.get("log_truncated")), "incomplete": bool(job.get("log_incomplete")),
                  "summary": job.get("summary")}
        if running:
            result["summary"] = self.jobs.summary(request_id)
            if self._result_overdue(job):
                result["result_overdue"] = True
        if offset is None:
            size = self.jobs.read_log(request_id, 0, 0)[1]
            end = size if end is None else min(size, end)
        limit = LOG_CHUNK_BYTES
        while True:
            start = max(0, end - limit) if offset is None else offset
            count = limit if end is None else min(limit, end - start)
            data, size = self.jobs.read_log(request_id, start, count)
            if start:
                # Begin at a character boundary so paging backward never splits one.
                skip = next((index for index, byte in enumerate(data[:4]) if byte & 0xC0 != 0x80), len(data[:4]))
                data, start = data[skip:], start + skip
            reached_snapshot_end = offset is not None and start + len(data) == end
            if not reached_snapshot_end and (running or start + len(data) < size):
                # The next chunk starts at the first byte of a split character.
                data = utf8_prefix(data)
            result.update(offset=start, next_offset=start + len(data), size=size, data=sanitize_log_text(data),
                          complete=not running and start + len(data) >= size)
            if len(canonical({"ok": True, "result": result}).encode()) <= MAX_MESSAGE - 64 or limit <= 256:
                break
            limit //= 2
        return self._fit_log(result)

    @staticmethod
    def _fit_log(result: dict) -> dict:
        while result["summary"] and len(canonical({"ok": True, "result": result}).encode()) > MAX_MESSAGE - 64:
            result["summary"] = result["summary"][len(result["summary"]) // 2 + 1:] or None
        return result

    def decide(self, request_id: str, fingerprint: str, approve: bool, actor: str) -> dict:
        if not isinstance(actor, str) or not actor or len(actor) > 128 or any(ord(c) < 32 for c in actor):
            raise ValueError("Invalid approver identity")
        with self.lock, self.db:
            self._expire()
            row = self._get(request_id)
            if row["state"] != "pending" or fingerprint != row["digest"]:
                raise ValueError("Request is no longer pending or the reviewed plan changed")
            if row["plan"]["policy_digest"] != digest(self.policy_loader()):
                self._transition(request_id, "invalidated", "policy-change")
            else:
                self._transition(request_id, "approved" if approve else "denied", actor)
                if approve and row["plan"]["operation"] == "software.install" and row["plan"]["parameters"]["scope"] == "saved":
                    self._transition(request_id, "awaiting_controller", actor)
            return self._get(request_id)

    def execute_next(self) -> bool:
        with self.lock, self.db:
            self._expire()
            # Also protects against accidental multiple worker threads.
            if self.db.execute("SELECT 1 FROM requests WHERE state='executing'").fetchone():
                return False
            running = self.db.execute("SELECT count(*) FROM requests WHERE state IN ('running','stopping')").fetchone()[0]
            # Jobs wait for a free slot; other approved actions are not held behind them.
            row = self.db.execute(
                "SELECT id FROM requests WHERE state IN ('approved','ready') "
                f"AND (? OR json_extract(plan,'$.operation') NOT IN ({_JOB_SQL})) ORDER BY created LIMIT 1",
                (running < MAX_RUNNING_JOBS,)).fetchone()
            if row is None:
                return False
            request = self._get(row["id"])
            plan = request["plan"]
            if not self._still_valid(request):
                self._transition(request["id"], "invalidated",
                                 "secret-change" if plan["operation"] in SECRET_OPERATIONS else "policy-change")
                return True
            if plan["operation"] == "software.install" and plan["parameters"]["scope"] == "saved" and not request["saved_for_rebuild"]:
                self._transition(request["id"], "awaiting_controller", request["actor"])
                return True
            self._transition(request["id"], "executing", request["actor"])
        # The execution claim must be durably committed BEFORE any side effect.
        if request["plan"]["operation"] in JOB_OPERATIONS:
            try:
                execution = self.jobs.start(request["id"], request["plan"])
            except Exception:
                # The unit may exist; polling reconciles its result or absence.
                execution = self._unconfirmed_job(request["id"], request["plan"])
            with self.lock, self.db:
                self.db.execute("UPDATE requests SET execution=? WHERE id=?", (canonical(execution), request["id"]))
                self._transition(request["id"], execution["state"], request["actor"])
            return True
        try:
            if request["plan"]["operation"] == "headscale.admin":
                parameters = dict(request["plan"]["parameters"])
                action = parameters.pop("action")
                if action == "register":
                    parameters = {"user": parameters["user"], "auth_id": self.registrations.consume(request)}
                if action == "users_delete":
                    if any(node["user_id"] == parameters["id"] for node in _lazy("headscale_portal").snapshot()["nodes"]):
                        raise ValueError("Remove owned nodes first")
                _lazy("headscale_portal").native(action, parameters,
                                                 expected_endpoint=request["plan"]["headscale_endpoint"])
                result = ExecutionResult("succeeded", exit_code=0)
            elif request["plan"]["operation"] in SECRET_OPERATIONS:
                try:
                    with self.lock:
                        self.secrets.apply(request)
                    result = ExecutionResult("succeeded")
                except SecretError as exc:
                    result = ExecutionResult("failed", failure=str(exc))
            else:
                result = self.runner(request["plan"])
            if not isinstance(result, ExecutionResult) or result.state not in {"succeeded", "failed", "uncertain", "dispatched"}:
                result = ExecutionResult("uncertain", failure="invalid_executor_result")
        except Exception:
            result = ExecutionResult("uncertain", failure="executor_exception")
        with self.lock, self.db:
            self.db.execute("UPDATE requests SET execution=? WHERE id=?", (canonical(asdict(result)), request["id"]))
            self._transition(request["id"], result.state, request["actor"])
        return True

    def _job_outcome(self, request_id: str, execution: dict, now: float, monotonic: float) -> tuple[str, dict] | None:
        """Return a final outcome when known, without holding the broker lock."""
        job = dict(execution.get("job") or {})
        try:
            result = self.jobs.result(request_id)
        except (OSError, ValueError):
            # The job may still be active. Check its unit before releasing its slot.
            result = None
        if result is None:
            if monotonic < self._unit_checks.get(request_id, 0):
                return None
            self._unit_checks[request_id] = monotonic + JOB_UNIT_CHECK_SECONDS
            unit = self.jobs.unit_state(request_id)
            unconfirmed_at = job.get("launch_unconfirmed_at")
            if unit not in {"inactive", "failed"}:
                return None
            if unconfirmed_at is not None and now < unconfirmed_at + JOB_LAUNCH_GRACE_SECONDS:
                return None
            try:
                # The helper may have written its result just before exiting.
                result = self.jobs.result(request_id)
            except (OSError, ValueError):
                return "uncertain", {**execution, "state": "uncertain", "failure": "result_invalid", "job": job}
            if result is None:
                return "uncertain", {**execution, "state": "uncertain", "failure": "job_interrupted", "job": job}
        job.pop("launch_unconfirmed_at", None)
        job.update({key: result[key] for key in ("started", "finished", "log_bytes", "log_truncated",
                                                  "log_incomplete", "summary")})
        return result["state"], {"state": result["state"], "exit_code": result["exit_code"],
                                 "failure": result["failure"], "job": job}

    def poll_jobs(self) -> int:
        """Record finished jobs; return how many changed state."""
        with self.lock, self.db:
            rows = self.db.execute("SELECT id,execution FROM requests WHERE state IN ('running','stopping')").fetchall()
        now, monotonic = time.time(), time.monotonic()
        finished = 0
        for row in rows:
            execution = json.loads(row["execution"]) if row["execution"] else {}
            outcome = self._job_outcome(row["id"], execution, now, monotonic)
            if outcome is None:
                continue
            final, record = outcome
            with self.lock, self.db:
                current = self.db.execute("SELECT state,actor FROM requests WHERE id=?", (row["id"],)).fetchone()
                if current is None or current["state"] not in {"running", "stopping"}:
                    continue
                self.db.execute("UPDATE requests SET execution=? WHERE id=?", (canonical(record), row["id"]))
                self._transition(row["id"], final, current["actor"])
            self._unit_checks.pop(row["id"], None)
            finished += 1
        if finished:
            self._work_event.set()
        return finished

    def next_worker_wakeup(self, max_wait: float = 30.0) -> float:
        """Return seconds to sleep before the next expiry or scheduled housekeeping."""
        with self.lock:
            if self.db.execute(
                "SELECT 1 FROM requests WHERE state IN ('approved','ready') LIMIT 1"
            ).fetchone():
                # Only sleep briefly if all approved work is waiting on a job slot.
                running = self.db.execute(
                    "SELECT count(*) FROM requests WHERE state IN ('running','stopping')"
                ).fetchone()[0]
                if running < MAX_RUNNING_JOBS:
                    return 0.0
            row = self.db.execute(
                "SELECT MIN(expires) FROM requests WHERE state IN ('pending','approved','awaiting_controller')"
            ).fetchone()
        earliest = row[0] if row else None
        if earliest is None:
            return max_wait
        return max(0.05, min(max_wait, earliest - time.time()))

    def _next_monitor_wakeup(self, next_prune: float) -> float:
        """Sleep up to 1s while jobs or secret leases/grants are active; otherwise until next maintenance."""
        now_mono = time.monotonic()
        wait = max(0.1, next_prune - now_mono)
        with self.lock:
            has_jobs = self.db.execute(
                "SELECT 1 FROM requests WHERE state IN ('running','stopping') LIMIT 1"
            ).fetchone() is not None
            if has_jobs:
                return 1.0
            if self.secrets is not None:
                if getattr(self.secrets, "grants", None) or getattr(self.secrets, "_leases", None):
                    return 1.0
                next_maint = getattr(self.secrets, "_next_maintenance", None)
                if isinstance(next_maint, (int, float)):
                    wait = min(wait, max(0.1, next_maint - self.secrets.clock()))
        return min(wait, 60.0)

    def prune_jobs(self) -> None:
        """Expire job artifacts while keeping request and decision history."""
        with self.lock, self.db:
            keep = {row["id"] for row in self.db.execute(
                "SELECT id FROM requests WHERE state IN ('approved','executing','running','stopping')")}
            settled = ("SELECT id FROM requests WHERE created<? AND state NOT IN "
                       f"({','.join(repr(state) for state in ACTIVE_STATES)}) AND json_extract(plan,'$.operation') IN ({_SECRET_SQL})")
            oldest = (time.time() - SECRET_REQUEST_RETENTION_SECONDS,)
            self.db.execute(f"DELETE FROM events WHERE request_id IN ({settled})", oldest)
            self.db.execute(f"DELETE FROM requests WHERE id IN ({settled})", oldest)
        self.jobs.prune(keep)

    def monitor_jobs(self) -> None:
        """Reconcile jobs even while the execution worker waits for a fixed action."""
        next_prune = time.monotonic() + 60
        while True:
            self._monitor_event.clear()
            try:
                self.poll_jobs()
            except (OSError, ValueError, sqlite3.Error):
                print("Privileged job polling unavailable", file=sys.stderr)
            if self.secrets is not None:
                try:
                    with self.lock:
                        self.secrets.tick()
                except (OSError, ValueError, subprocess.SubprocessError):
                    print("Secret store maintenance unavailable", file=sys.stderr)
            if time.monotonic() >= next_prune:
                try:
                    self.prune_jobs()
                except (OSError, ValueError, sqlite3.Error):
                    print("Privileged job cleanup unavailable", file=sys.stderr)
                next_prune = time.monotonic() + 3600
            self._monitor_event.wait(self._next_monitor_wakeup(next_prune))

    def admin_catalog(self) -> dict:
        """Report fixed host-action availability to the isolated approver."""
        with self.lock, self.db:
            self._expire()
            policy = self.policy_loader()
            status = _lazy("job_status")()
            blocked = dict(status["blocked"])
            if policy["reboot"] == "deny":
                blocked.update({key: "Power control is denied by administrator policy."
                                for key in ("reboot", "reboot-warning", "shutdown")})
            if status.get("unit_state") not in {"inactive", "failed"}:
                for key in ADMIN_ACTIONS:
                    if key != "cancel-shutdown":
                        blocked.setdefault(key, "Maintenance is running or its state is unavailable. Refresh after checking its status.")
            if self.db.execute("SELECT 1 FROM requests WHERE state IN ('pending','approved','executing') AND json_extract(plan,'$.operation')='admin.run' LIMIT 1").fetchone():
                for key in ADMIN_ACTIONS:
                    blocked.setdefault(key, "Review or cancel the outstanding administration request first.")
            return {"blocked": blocked}

    def admin_preview(self, action: str) -> dict:
        """Review a fixed host action without creating a pending request."""
        with self.lock, self.db:
            self._expire()
            policy = self.policy_loader()
            plan = operation_plan(policy, policy["requester_uid"], "admin.run", {"action": action})
            blocked = self.admin_catalog()["blocked"]
            if blocked.get(action):
                raise ValueError(blocked[action])
            return {"plan": plan, "digest": digest(plan)}

    def admin_approve(self, action: str, fingerprint: str, actor: str) -> dict:
        """Only the approval identity may create and approve a reviewed fixed action."""
        with self.lock:
            preview = self.admin_preview(action)
            if fingerprint != preview["digest"]:
                raise ValueError("The reviewed action changed; open a fresh review")
            request = self.request(preview["plan"]["uid"], "admin.run", {"action": action}, "Administrator requested host action")
            # request() rereads policy. Preserve a pending request if it changed
            # during acceptance, and never approve a plan the browser did not see.
            if digest(request["plan"]) != fingerprint:
                raise ValueError("The reviewed action changed; inspect the pending request")
            return self.decide(request["id"], request["digest"], True, actor)

    @staticmethod
    def _target(plan: dict) -> str:
        """Name what a request acts on, without its arguments."""
        if plan["operation"] == "secret.archive":
            return plan["secrets"][0]["name"] if len(plan["secrets"]) == 1 else f"{len(plan['secrets'])} secrets"
        key = {"admin.run": "action", "software.install": "name", "service.restart": "unit", "script.run": "interpreter",
               "secret.grant": "name"}.get(plan["operation"])
        return plan["parameters"][key] if key else ""

    def _secret_call(self, message: dict, uid: int, *, owner: bool, holder: Holder | None) -> dict:
        """Route the store's calls. Its errors never contain a value, so callers can see them."""
        if self.secrets is None:
            raise BrokerRequestRejected("The secret store is unavailable")
        if set(message) != {"action", "call", "arguments"} | ({"actor"} if owner else set()):
            raise BrokerRequestRejected("Invalid secret request")
        try:
            with self.lock:
                if owner:
                    result = self.secrets.owner_call(message["actor"], message["call"], message["arguments"])
                else:
                    if holder is None:
                        raise BrokerPermissionRejected("The calling process could not be identified")
                    result = self.secrets.requester_call(uid, holder, message["call"], message["arguments"])
                self._monitor_event.set()
                return result
        except SecretError as exc:
            raise BrokerRequestRejected(str(exc)) from exc

    def dispatch(self, message: object, uid: int, *, approval: bool = False, holder: Callable[[], Holder | None] = lambda: None) -> dict:
        if not isinstance(message, dict):
            raise ValueError("Expected an object")
        action = message.get("action")
        if action == "secrets":
            owner = approval or uid == 0
            return self._secret_call(message, uid, owner=owner, holder=None if owner else holder())
        if uid == 0 and not approval:
            return self.controller_request(message)
        if not approval and action in {"headscale-inspect", "headscale-register"}:
            with self.lock:
                if uid != self.policy_loader()["requester_uid"]:
                    raise PermissionError("Account is not authorized")
                portal = _lazy("headscale_portal")
                portal.require_installed()
                if action == "headscale-inspect" and set(message) == {"action"}:
                    result = portal.snapshot()
                    if len(canonical(result).encode()) > MAX_MESSAGE - 512:
                        raise ValueError("Headscale inventory exceeds portal limit")
                    return result
                if action == "headscale-register" and set(message) == {"action", "user", "code"}:
                    user = message["user"]
                    portal.validate_action({"action": "register", "user": user, "token": "0" * 32, "code": "0" * portal.CODE_LENGTH})
                    try:
                        auth_id = portal.pending_device(message["code"])
                        token = self.registrations.capture(uid, user, auth_id)
                    except ValueError as exc:
                        raise BrokerRequestRejected(str(exc)) from None
                    try:
                        request = self.request(uid, "headscale.admin", {
                            "action": "register", "user": user, "token": token, "code": auth_id[-portal.CODE_LENGTH:]}, "")
                        self.registrations.bind(token, request)
                        return request
                    except Exception:
                        self.registrations.discard(token)
                        raise
                raise ValueError("Invalid Headscale request")
        if approval and action == "admin-catalog" and set(message) == {"action"}:
            return self.admin_catalog()
        if approval and action == "admin-preview" and set(message) == {"action", "admin_action"}:
            return self.admin_preview(message["admin_action"])
        if approval and action == "admin-approve" and set(message) == {"action", "admin_action", "digest", "actor"}:
            return self.admin_approve(message["admin_action"], message["digest"], message["actor"])
        if not approval and action == "routine-status" and set(message) == {"action"}:
            policy = self.policy_loader()
            if uid != policy["requester_uid"]:
                raise PermissionError("Account is not authorized")
            result = _lazy("routine_job_status")()
            result["other_active"] = _lazy("data_job_status")().get("unit_state") in {"active", "activating", "deactivating"}
            try:
                protected_path(ROUTINE_HELPER)
            except (OSError, ValueError):
                result["available"] = False
            with self.lock, self.db:
                self._expire()
                rows = self.db.execute("SELECT id,created,expires,state,plan,execution FROM requests WHERE uid=? AND json_extract(plan,'$.operation')='data.routine' ORDER BY created DESC LIMIT 10", (uid,)).fetchall()
                result["requests"] = [{"id": row["id"], "created": row["created"], "expires": row["expires"], "state": row["state"],
                    "parameters": json.loads(row["plan"])["parameters"],
                    "execution": json.loads(row["execution"]) if row["execution"] else None,
                    "review_url": policy["origin"] + "/requests/" + row["id"]} for row in rows]
                result["outstanding"] = self.db.execute("SELECT 1 FROM requests WHERE state IN ('pending','approved','executing') AND json_extract(plan,'$.operation') IN ('data.run','data.routine') LIMIT 1").fetchone() is not None
                while result["requests"] and len(canonical({"ok": True, "result": result}).encode()) > MAX_MESSAGE:
                    result["requests"].pop()
            return result
        if not approval and action == "samba-discard-password" and set(message) == {"action", "job_id"}:
            with self.lock:
                policy = self.policy_loader()
                if uid != policy["requester_uid"]:
                    raise PermissionError("Account is not authorized")
                if self.db.execute("SELECT 1 FROM requests WHERE json_extract(plan,'$.operation')='samba.account' AND json_extract(plan,'$.parameters.job_id')=? LIMIT 1",
                                   (message["job_id"],)).fetchone():
                    raise ValueError("Inspect or cancel the accepted Samba password request")
                _lazy("discard_password")(message["job_id"])
                return {"discarded": True}
        if not approval and action == "samba-stage-password" and set(message) == {"action", "parameters", "password"}:
            with self.lock:
                policy = self.policy_loader()
                plan = operation_plan(policy, uid, "samba.account", message["parameters"])
                if (plan["parameters"]["action"] not in PASSWORD_ACTIONS
                        or self.db.execute("SELECT 1 FROM requests WHERE json_extract(plan,'$.operation')='samba.account' AND json_extract(plan,'$.parameters.job_id')=? LIMIT 1",
                                           (plan["parameters"]["job_id"],)).fetchone()):
                    raise ValueError("Invalid or previously used password staging identity")
                protected_path(SAMBA_ACCOUNT_HELPER)
                return _lazy("stage_password")(plan["parameters"], message["password"], uid)
        if not approval and action == "share-status" and set(message) == {"action"}:
            policy = self.policy_loader()
            if uid != policy["requester_uid"]:
                raise PermissionError("Account is not authorized")
            status = _lazy("share_job_status")()
            try:
                protected_path(SHARE_HELPER)
            except (OSError, ValueError):
                status["available"] = False
            with self.lock, self.db:
                self._expire()
                rows = self.db.execute("SELECT id,created,expires,state,plan FROM requests WHERE uid=? AND json_extract(plan,'$.operation')='samba.shares' ORDER BY created DESC LIMIT 10", (uid,)).fetchall()
                records = []
                for row in rows:
                    parameters = json.loads(row["plan"])["parameters"]
                    records.append({"id": row["id"], "created": row["created"], "expires": row["expires"],
                                    "state": row["state"], "name": share_name(parameters), "label": share_label(parameters),
                                    "job_id": parameters["job_id"], "review_url": policy["origin"] + "/requests/" + row["id"]})
                outstanding = self.db.execute("SELECT 1 FROM requests WHERE state IN ('pending','approved','executing') AND json_extract(plan,'$.operation') IN ('samba.account','samba.shares') LIMIT 1").fetchone() is not None
            return {**status, "requests": records, "outstanding": outstanding}
        if not approval and action == "samba-status" and set(message) == {"action"}:
            policy = self.policy_loader()
            if uid != policy["requester_uid"]:
                raise PermissionError("Account is not authorized")
            try:
                protected_path(SAMBA_ACCOUNT_HELPER)
                available = True
            except (OSError, ValueError):
                available = False
            with self.lock, self.db:
                self._expire()
                rows = self.db.execute("SELECT id,created,expires,state,plan,execution FROM requests WHERE uid=? AND json_extract(plan,'$.operation')='samba.account' ORDER BY created DESC LIMIT 10", (uid,)).fetchall()
                result = {"available": available, "requests": [{"id": row["id"], "created": row["created"],
                    "expires": row["expires"], "state": row["state"], "parameters": json.loads(row["plan"])["parameters"],
                    "execution": json.loads(row["execution"]) if row["execution"] else None,
                    "review_url": policy["origin"] + "/requests/" + row["id"]} for row in rows]}
                result["outstanding"] = self.db.execute("SELECT 1 FROM requests WHERE state IN ('pending','approved','executing') AND json_extract(plan,'$.operation') IN ('samba.account','samba.shares') LIMIT 1").fetchone() is not None
            return result
        if not approval and action == "data-status" and set(message) == {"action"}:
            policy = self.policy_loader()
            if uid != policy["requester_uid"]:
                raise PermissionError("Account is not authorized")
            result = _lazy("data_job_status")()
            result["other_active"] = _lazy("routine_job_status")().get("unit_state") in {"active", "activating", "deactivating"}
            with self.lock, self.db:
                self._expire()
                result["outstanding"] = self.db.execute("SELECT 1 FROM requests WHERE state IN ('pending','approved','executing') AND json_extract(plan,'$.operation') IN ('data.run','data.routine') LIMIT 1").fetchone() is not None
                rows = self.db.execute("SELECT id,created,expires,state,plan,execution FROM requests WHERE uid=? AND json_extract(plan,'$.operation')='data.run' ORDER BY created DESC LIMIT 10", (uid,)).fetchall()
                result["requests"] = [{"id": row["id"], "created": row["created"], "expires": row["expires"], "state": row["state"],
                    "parameters": json.loads(row["plan"])["parameters"],
                    "execution": json.loads(row["execution"]) if row["execution"] else None,
                    "review_url": policy["origin"] + "/requests/" + row["id"]}
                    for row in rows]
                while len(result["requests"]) > 1 and len(canonical({"ok": True, "result": result}).encode()) >= MAX_MESSAGE:
                    result["requests"].pop()
                if result["requests"] and len(canonical({"ok": True, "result": result}).encode()) >= MAX_MESSAGE:
                    # A large latest result and another exact batch may not fit
                    # together. Keep the newest request inspectable/cancellable;
                    # its full targets remain available through request status.
                    row = result["requests"][0]
                    parameters = row["parameters"]
                    row["target_count"] = len(parameters["items"]) if "items" in parameters else 1
                    row["parameters"] = {key: parameters[key] for key in ("action", "job_id")}
                if len(canonical({"ok": True, "result": result}).encode()) >= MAX_MESSAGE:
                    result["latest"] = {}
                    result["latest_omitted"] = True
            return result
        if not approval and action == "admin-status" and set(message) == {"action"}:
            policy = self.policy_loader()
            if uid != policy["requester_uid"]:
                raise PermissionError("Account is not authorized")
            result = _lazy("job_status")()
            result["restartable_services"] = sorted(policy["services"])
            if policy["reboot"] == "deny":
                result["blocked"].update({key: "Power control is denied by administrator policy." for key in ("reboot", "reboot-warning", "shutdown")})
            with self.lock, self.db:
                self._expire()
                rows = self.db.execute(
                    "SELECT id,created,state,plan FROM requests "
                    "WHERE uid=? AND json_extract(plan,'$.operation')='admin.run' "
                    "ORDER BY created DESC LIMIT 20",
                    (uid,),
                ).fetchall()
                result["requests"] = [
                    {
                        "id": row["id"],
                        "created": row["created"],
                        "state": row["state"],
                        "action": json.loads(row["plan"])["parameters"]["action"],
                        "review_url": policy["origin"] + "/requests/" + row["id"],
                    }
                    for row in rows
                ]
                # The panel can inspect its account's broker work, but receives
                # neither approval authority nor potentially sensitive argv.
                rows = self.db.execute(f"SELECT id,created,expires,state,plan,execution FROM requests WHERE uid=? ORDER BY {_REVIEW_ORDER} LIMIT 20", (uid,)).fetchall()
                result["privilege_requests"] = []
                for row in rows:
                    plan = json.loads(row["plan"])
                    target = "" if plan["operation"] == "software.install" else self._target(plan)
                    execution = self._visible_execution(row["id"], row["state"], plan,
                                                        json.loads(row["execution"]) if row["execution"] else None, uid)
                    record = {"id": row["id"], "created": row["created"],
                        "expires": row["expires"], "state": row["state"], "operation": plan["operation"],
                        "target": target, "execution": execution,
                        "review_url": policy["origin"] + "/requests/" + row["id"]}
                    if plan["operation"] in JOB_OPERATIONS:
                        record["output_shared"] = plan["parameters"].get("output", "private") == "requester"
                        if execution and isinstance(execution.get("job"), dict) and execution["job"].get("summary"):
                            # Keep the list bounded; full status carries the whole summary.
                            execution["job"]["summary"] = execution["job"]["summary"][-300:]
                    result["privilege_requests"].append(record)
                result["running_jobs"] = self.db.execute("SELECT count(*) FROM requests WHERE state IN ('running','stopping')").fetchone()[0]
                while (result["privilege_requests"] or result["requests"]) and len(canonical({"ok": True, "result": result}).encode()) > MAX_MESSAGE:
                    (result["privilege_requests"] or result["requests"]).pop()
            return result
        if action == ("list" if approval else "owned-requests") and set(message) - {"page"} == {"action"}:
            if not approval and uid != self.policy_loader()["requester_uid"]:
                raise PermissionError("Account is not authorized")
            page = message.get("page", 0)
            if type(page) is not int or not 0 <= page <= MAX_REQUEST_PAGE:
                raise BrokerRequestRejected("Invalid page")
            with self.lock, self.db:
                self._expire()
                scope = "" if approval else "WHERE uid=?"
                rows = self.db.execute(f"SELECT id,uid,created,state,plan FROM requests {scope} ORDER BY {_REVIEW_ORDER} LIMIT ? OFFSET ?",
                                       (*(() if approval else (uid,)), REQUESTS_PER_PAGE + 1, page * REQUESTS_PER_PAGE)).fetchall()
                records = []
                for row in rows[:REQUESTS_PER_PAGE]:
                    plan = json.loads(row["plan"])
                    records.append({"id": row["id"], "uid": row["uid"], "created": row["created"],
                                    "state": row["state"], "operation": plan["operation"], "target": self._target(plan)})
                running = self.db.execute("SELECT count(*) FROM requests WHERE state IN ('running','stopping')").fetchone()[0]
                return {"requests": records, "page": page,
                        "more": page < MAX_REQUEST_PAGE and len(rows) > REQUESTS_PER_PAGE, "running_jobs": running}
        if action == "status" and set(message) == {"action", "id"}:
            return self.status(message["id"], None if approval else uid)
        if not approval and action == "cancel" and set(message) == {"action", "id"}:
            return self.cancel(message["id"], uid)
        if action == "stop" and set(message) == ({"action", "id", "actor"} if approval else {"action", "id"}):
            if not approval and uid != self.policy_loader()["requester_uid"]:
                raise PermissionError("Account is not authorized")
            return self.stop(message["id"], message["actor"] if approval else f"uid:{uid}", None if approval else uid)
        if action == "log" and set(message) - {"end"} == {"action", "id", "offset"}:
            if not approval and uid != self.policy_loader()["requester_uid"]:
                raise PermissionError("Account is not authorized")
            return self.log(message["id"], message["offset"], None if approval else uid, end=message.get("end"))
        if not approval and action == "request" and set(message) - {"review_seconds"} == {"action", "operation", "parameters", "reason"}:
            if message["operation"] in SECRET_OPERATIONS:
                # Those plans name the calling thread, which only the broker may state.
                raise BrokerRequestRejected("Request secrets with: basaltw agent secrets request")
            return self.request(uid, message["operation"], message["parameters"], message["reason"],
                                review_seconds=message.get("review_seconds"))
        if approval and action == "decide" and set(message) == {"action", "id", "digest", "approve", "actor"}:
            if type(message["approve"]) is not bool:
                raise ValueError("approve must be a boolean")
            return self.decide(message["id"], message["digest"], message["approve"], message["actor"])
        raise PermissionError("Action is not available on this interface")

    def controller_request(self, message: dict) -> dict:
        """Only a local root peer (normally the owning controller over SSH) can acknowledge persistence."""
        action = message.get("action")
        with self.lock, self.db:
            self._expire()
            if action == "software-queue" and set(message) == {"action"}:
                rows = self.db.execute("SELECT id,digest,plan FROM requests WHERE state IN ('awaiting_controller','saving') ORDER BY created LIMIT 8")
                items = []
                for row in rows:
                    info = json.loads(row["plan"])["software"]
                    items.append({"id": row["id"], "digest": row["digest"], "profile": info["profile"], "username": info["username"]})
                return {"requests": items}
            if action not in {"software-claim", "software-saved"} or set(message) != {"action", "id", "digest"}:
                raise PermissionError("Unsupported controller operation")
            row = self._get(message["id"])
            plan = row["plan"]
            if (plan["operation"] != "software.install" or plan["parameters"]["scope"] != "saved"
                    or row["digest"] != message["digest"]):
                raise ValueError("Software approval mismatch")
            if action == "software-claim":
                if row["state"] == "awaiting_controller":
                    try:
                        valid = plan == operation_plan(self.policy_loader(), row["uid"], "software.install", plan["parameters"])
                    except (OSError, ValueError, subprocess.SubprocessError):
                        valid = False
                    self._transition(row["id"], "saving" if valid else "invalidated", "controller")
                elif (row["state"] not in {"saving", "cancelled", "expired", "invalidated"}
                      and not row["saved_for_rebuild"]):
                    raise ValueError("Software request is no longer available for this action")
            elif action == "software-saved" and row["state"] == "saving":
                self._transition(row["id"], "ready", "controller")
            elif not row["saved_for_rebuild"]:
                raise ValueError("Software request is no longer available for this action")
            return self._get(row["id"])


class Handler(socketserver.StreamRequestHandler):
    def holder(self) -> Holder | None:
        """Identify the calling thread while a process descriptor proves its PID was not reused."""
        try:
            descriptor = self.request.getsockopt(socket.SOL_SOCKET, SO_PEERPIDFD)
        except OSError as exc:
            if exc.errno != errno.ENOPROTOOPT:
                return None
            # Kernels before 6.5 can only open it by number.
            descriptor = None
        pid = struct.unpack("3i", self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[0]
        try:
            descriptor = os.pidfd_open(pid) if descriptor is None else descriptor
            holder = identify(pid)
            signal.pidfd_send_signal(descriptor, 0)
            return holder
        except (OSError, ValueError):
            return None
        finally:
            if descriptor is not None:
                os.close(descriptor)

    def handle(self) -> None:
        self.request.settimeout(3)
        try:
            _pid, uid, _gid = struct.unpack("3i", self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if uid != self.server.allowed_uid and not (uid == 0 and not self.server.approval):
                raise PermissionError("Unauthorized peer")
            raw = self.rfile.readline(MAX_MESSAGE + 1)
            if len(raw) > MAX_MESSAGE or not raw.endswith(b"\n"):
                raise ValueError("Invalid message size or framing")
            result = self.server.broker.dispatch(json.loads(raw), uid, approval=self.server.approval, holder=self.holder)
            response = {"ok": True, "result": result}
        except (BrokerRequestRejected, BrokerPermissionRejected) as exc:
            response = {"ok": False, "code": "request_rejected", "error": str(exc)}
        except (OSError, ValueError, PermissionError, RuntimeError, subprocess.SubprocessError, RecursionError, sqlite3.Error):
            response = {"ok": False, "error": "Broker rejected the request or could not persist it; inspect request status before retrying"}
        self.wfile.write((canonical(response) + "\n").encode())


class Server(socketserver.UnixStreamServer):
    def handle_error(self, request, client_address) -> None:
        # Do not log request content or tracebacks from disconnected clients.
        print("Broker connection failed", file=sys.stderr)


def open_secrets(broker: Broker) -> SecretService | None:
    """Open the store. A damaged one must not take privilege approvals down with it."""
    def run(command, **options):
        return subprocess.run(command, text=True, timeout=10, stdin=subprocess.DEVNULL, env=ENVIRONMENT, cwd="/", **options)

    try:
        store = SecretStore()
        return SecretService(store, UseLog(os.path.join(store.root, "use.log")), submit=broker.request,
                             policy=broker.policy_loader, escalation=lambda uid: root_path(uid, run),
                             alive=lambda: running_keys(broker.policy_loader()["requester_uid"]), leases=LeaseRunner())
    except (OSError, ValueError) as exc:
        print("The secret store is unavailable: " + type(exc).__name__, file=sys.stderr)
        return None


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    if os.geteuid() != 0:
        raise SystemExit("Broker requires root")
    os.umask(0o077)
    policy = load_policy()
    protected_path(os.path.dirname(DATABASE_PATH), directory=True)
    protected_path(os.path.dirname(REQUEST_SOCKET), directory=True)
    if os.path.lexists(DATABASE_PATH):
        protected_path(DATABASE_PATH)
    # Refuse two brokers, including manual invocations outside systemd.
    lock = open(DATABASE_PATH + ".lock", "a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    broker = Broker(DATABASE_PATH, secret_service=open_secrets)
    _lazy("prune_passwords")(clear=True)
    approver = pwd.getpwnam(WEB_USER)
    requester = pwd.getpwuid(policy["requester_uid"])
    servers = []
    for path, account, approval in ((REQUEST_SOCKET, requester, False), (APPROVAL_SOCKET, approver, True)):
        if os.path.lexists(path):
            os.unlink(path)
        server = Server(path, Handler)
        server.broker, server.allowed_uid, server.approval = broker, account.pw_uid, approval
        os.chown(path, 0, account.pw_gid)
        os.chmod(path, 0o660)
        servers.append(server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
    next_password_cleanup = time.monotonic() + 30
    threading.Thread(target=broker.monitor_jobs, daemon=True).start()
    while True:
        broker._work_event.clear()
        now_mono = time.monotonic()
        if now_mono >= next_password_cleanup:
            try:
                _lazy("prune_passwords")()
            except (OSError, ValueError, subprocess.SubprocessError):
                print("Samba password staging cleanup unavailable", file=sys.stderr)
            next_password_cleanup = now_mono + 30
        if not broker.execute_next():
            wait = broker.next_worker_wakeup(max(0.05, next_password_cleanup - time.monotonic()))
            if wait > 0:
                broker._work_event.wait(wait)


if __name__ == "__main__":
    main()
