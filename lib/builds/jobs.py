"""Durable, single-host admission and worker leases for on-demand builds.

This module owns queued build identity and one host-wide worker slot. It does
not authenticate callers, authorize projects, check source readiness, supervise
commands, or execute builds. Callers pass an authenticated owner and keep the
worker lease until every supervised process and cleanup action has stopped.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import errno
import fcntl
import hashlib
import math
import os
import secrets
import stat
import threading
import time
from typing import Any

from lib.builds.job_archive import check_archive_file, open_archive
from lib.builds.protocol import (
    MAX_ARTIFACT_BYTES,
    MAX_DESCRIPTOR_BYTES,
    decode_document,
    encode_document,
    parse_build_request_with_digest,
    validate_artifact_for_request,
)
from lib.builds.values import SHA256_PATTERN, bounded_integer, build_owner, file_identity, hexadecimal, timestamp
from lib.setup_directories import directory_fd
from lib.validation import validate_filesystem_path


MAX_OPERATIONS = 4096
MAX_SEQUENCE = 2**63 - 1
MAX_STORE_BYTES = 16 * 1024 * 1024
DEFAULT_QUEUE_TTL_SECONDS = 900
DEFAULT_MAX_QUEUE_LENGTH = 8
MAX_QUEUE_TTL_SECONDS = 7 * 24 * 60 * 60

_STATES = frozenset({"queued", "running", "succeeded", "failed", "cancelled", "expired", "uncertain"})
_REASONS = {
    "failed": "build_failed",
    "cancelled": "cancelled",
    "expired": "queue_expired",
    "uncertain": "worker_interrupted",
}
_RECORD_FIELDS = frozenset({
    "request_id", "owner", "request_sha256", "request", "sequence",
    "created_at", "expires_at", "state", "cancel_requested", "started_at",
    "finished_at", "lease_id", "artifact", "reason",
})
_ARTIFACT_FIELDS = frozenset({"sha256", "size", "descriptor"})
_ARTIFACT_IDENTITY_FIELDS = frozenset({
    "sha256", "size", "descriptor_sha256", "request_id", "request_sha256",
    "project", "source", "platform",
})
_ARTIFACT_SIZE_LIMIT = MAX_ARTIFACT_BYTES + MAX_DESCRIPTOR_BYTES + 1024
_INITIALIZED = b"basaltwater-build-jobs-v1\n"
_CERTAIN_TERMINAL = frozenset({"succeeded", "failed", "cancelled", "expired"})
_ARCHIVE_RECEIPT_BYTES = 16 * 1024
_ARCHIVE_ROW = ("SELECT owner, request_digest, source_size, intent_digest, receipt "
                "FROM receipts WHERE request_id = ?")


def _empty_state() -> dict[str, Any]:
    return {
        "schema": 1,
        "draining": False,
        "last_sequence": 0,
        "last_time": 0.0,
        "jobs": {},
    }


def _artifact_identity(value: object, request: dict[str, Any]) -> dict[str, Any]:
    """Verify an artifact descriptor and retain only its bounded identity."""
    if not isinstance(value, dict) or set(value) != _ARTIFACT_FIELDS:
        raise ValueError("A successful build requires digest, size, and descriptor")
    digest = hexadecimal(value["sha256"], "Artifact digest", SHA256_PATTERN)
    size = bounded_integer(value["size"], 1, _ARTIFACT_SIZE_LIMIT, "Artifact bundle size")
    descriptor = validate_artifact_for_request(value["descriptor"], request)
    descriptor_bytes = encode_document(descriptor, maximum=MAX_DESCRIPTOR_BYTES)
    return {
        "sha256": digest,
        "size": size,
        "descriptor_sha256": hashlib.sha256(descriptor_bytes).hexdigest(),
        "request_id": request["request_id"],
        "request_sha256": descriptor["request_sha256"],
        "project": request["project"],
        "source": dict(request["source"]),
        "platform": dict(request["platform"]),
    }


def _validate_artifact_identity(
    value: object,
    request: dict[str, Any],
    request_sha256: str,
) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != _ARTIFACT_IDENTITY_FIELDS:
        raise ValueError("Build store contains an invalid artifact identity")
    result = {
        "sha256": hexadecimal(value["sha256"], "Artifact digest", SHA256_PATTERN),
        "size": bounded_integer(value["size"], 1, _ARTIFACT_SIZE_LIMIT, "Artifact bundle size"),
        "descriptor_sha256": hexadecimal(value["descriptor_sha256"], "Descriptor digest", SHA256_PATTERN),
        "request_id": hexadecimal(value["request_id"], "Request ID"),
        "request_sha256": hexadecimal(value["request_sha256"], "Request digest", SHA256_PATTERN),
        "project": value["project"],
        "source": value["source"],
        "platform": value["platform"],
    }
    expected = {
        "request_id": request["request_id"],
        "request_sha256": request_sha256,
        "project": request["project"],
        "source": request["source"],
        "platform": request["platform"],
    }
    if any(result[key] != expected[key] for key in expected):
        raise ValueError("Build store artifact identity does not match its request")
    result["source"] = dict(result["source"])
    result["platform"] = dict(result["platform"])
    return result


def _validate_record(key: object, value: object) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != _RECORD_FIELDS:
        raise ValueError("Build store contains an invalid job record")
    record = dict(value)
    record["request_id"] = hexadecimal(key, "Request ID")
    if record["request_id"] != value["request_id"]:
        raise ValueError("Build job key does not match its request ID")
    record["owner"] = build_owner(record["owner"])
    request, computed_digest = parse_build_request_with_digest(record["request"])
    if request["request_id"] != record["request_id"]:
        raise ValueError("Build job request ID does not match its record")
    record["request"] = request
    record["request_sha256"] = hexadecimal(record["request_sha256"], "Request digest", SHA256_PATTERN)
    if record["request_sha256"] != computed_digest:
        raise ValueError("Build job request digest does not match its request")
    record["sequence"] = bounded_integer(record["sequence"], 1, MAX_SEQUENCE, "Submission sequence")
    record["created_at"] = timestamp(record["created_at"], "Build creation time")
    record["expires_at"] = timestamp(record["expires_at"], "Build expiry")
    if record["expires_at"] <= record["created_at"]:
        raise ValueError("Build expiry must follow its creation time")
    state = record["state"]
    if not isinstance(state, str) or state not in _STATES:
        raise ValueError("Build job state is invalid")
    if type(record["cancel_requested"]) is not bool:
        raise ValueError("Build cancellation flag is invalid")
    started = record["started_at"]
    finished = record["finished_at"]
    if started is not None:
        record["started_at"] = timestamp(started, "Build start time")
        if record["started_at"] < record["created_at"]:
            raise ValueError("Build start time precedes submission")
        if record["started_at"] >= record["expires_at"]:
            raise ValueError("Build start time follows queue expiry")
    if finished is not None:
        record["finished_at"] = timestamp(finished, "Build finish time")
        if record["finished_at"] < record["created_at"]:
            raise ValueError("Build finish time precedes submission")
    if (record["started_at"] is not None and record["finished_at"] is not None
            and record["finished_at"] < record["started_at"]):
        raise ValueError("Build finish time precedes its start")
    lease_id = record["lease_id"]
    if lease_id is not None:
        record["lease_id"] = hexadecimal(lease_id, "Worker lease ID")
    if state == "queued":
        if (started is not None or finished is not None or lease_id is not None
                or record["artifact"] is not None or record["reason"] is not None
                or record["cancel_requested"]):
            raise ValueError("Queued build job contains started or terminal metadata")
    elif state == "running":
        if (started is None or finished is not None or lease_id is None
                or record["artifact"] is not None or record["reason"] is not None):
            raise ValueError("Running build job contains invalid lease or terminal metadata")
    else:
        if finished is None or lease_id is not None:
            raise ValueError("Terminal build job is missing its finish time or retains a lease")
        expected_reason = _REASONS.get(state)
        if record["reason"] != expected_reason:
            raise ValueError("Terminal build job reason is invalid")
        if state == "succeeded":
            if started is None or record["artifact"] is None or record["cancel_requested"]:
                raise ValueError("Successful build job has invalid artifact or cancellation metadata")
            record["artifact"] = _validate_artifact_identity(record["artifact"], request, computed_digest)
        elif record["artifact"] is not None:
            raise ValueError("Unsuccessful build job cannot retain an artifact")
        elif state == "expired":
            if started is not None or record["cancel_requested"]:
                raise ValueError("Expired build job has invalid start or cancellation metadata")
        elif started is None:
            if state != "cancelled" or not record["cancel_requested"]:
                raise ValueError("Terminal build job is missing its start time")
        elif state == "cancelled" and not record["cancel_requested"]:
            raise ValueError("Cancelled running build was not cancellation-requested")
    return record


def _validate_state(value: object) -> dict[str, Any]:
    fields = {"schema", "draining", "last_sequence", "last_time", "jobs"}
    if (not isinstance(value, dict)
            or type(value.get("schema")) is not int or value["schema"] not in {1, 2}
            or set(value) != (fields if value["schema"] == 1 else fields | {"archive_checkpoint", "rotation"})):
        raise ValueError("Build store has an unsupported or invalid schema")
    if type(value["draining"]) is not bool:
        raise ValueError("Build store draining state is invalid")
    last_sequence = bounded_integer(value["last_sequence"], 0, MAX_SEQUENCE, "Last submission sequence")
    last_time = timestamp(value["last_time"], "Build store clock")
    jobs = value["jobs"]
    if not isinstance(jobs, dict) or len(jobs) > MAX_OPERATIONS:
        raise ValueError("Build store exceeds its operation limit")
    records = {key: _validate_record(key, record) for key, record in jobs.items()}
    sequences = {record["sequence"] for record in records.values()}
    if len(sequences) != len(records) or max(sequences, default=0) > last_sequence:
        raise ValueError("Build store submission sequence is incomplete or duplicated")
    if value["schema"] == 1 and len(records) != last_sequence:
        raise ValueError("Build store sequence does not match retained operations")
    rotation = value.get("rotation")
    if value["schema"] == 2:
        checkpoint = hexadecimal(value["archive_checkpoint"], "Last archived request ID")
        if last_sequence <= len(records) or checkpoint in records:
            raise ValueError("Build store rotation lacks archived sequence history")
    if rotation is not None:
        if not isinstance(rotation, dict) or set(rotation) != {"request_id", "intent_sha256"}:
            raise ValueError("Invalid pending build history rotation")
        identifier = hexadecimal(rotation["request_id"], "Rotating request ID")
        hexadecimal(rotation["intent_sha256"], "Rotating input digest", SHA256_PATTERN)
        if identifier != checkpoint:
            raise ValueError("Rotating build job differs from the archive checkpoint")
    if any(record["created_at"] > last_time for record in records.values()):
        raise ValueError("Build store creation time is ahead of its durable clock")
    if any(record["expires_at"] <= last_time for record in records.values() if record["state"] == "queued"):
        raise ValueError("Build store contains queued work past its durable clock")
    if any(record["finished_at"] < record["expires_at"]
           for record in records.values() if record["state"] == "expired"):
        raise ValueError("Expired build job finished before its queue expiry")
    if any(record["started_at"] is not None and record["started_at"] > last_time
           for record in records.values()):
        raise ValueError("Build store start time is ahead of its durable clock")
    if any(record["finished_at"] is not None and record["finished_at"] > last_time
           for record in records.values()):
        raise ValueError("Build store finish time is ahead of its durable clock")
    if sum(record["state"] == "running" for record in records.values()) > 1:
        raise ValueError("Build store contains multiple active worker claims")
    return {**value, "last_time": last_time, "jobs": records}


def _check_lifecycle_capacity(state: dict[str, Any]) -> None:
    """Reserve encoded space for every live job before accepting another.

    This deliberately oversized projection is only for sizing, never storage:
    it combines the longest state/reason, a lease and a successful artifact.
    JSON encodings of finite nonnegative float timestamps fit within 32 bytes;
    a 32-character string (including its extra quotes) bounds future clocks.
    Terminal records and immutable request fields retain their exact encoding.
    """
    # Starting a rotation removes a full terminal job in the same ledger
    # write that adds its smaller pending input marker.
    future = {**state, "last_time": "0" * 32, "draining": False, "jobs": {}}
    for identifier, record in state["jobs"].items():
        projected = record
        if record["state"] in {"queued", "running"}:
            request = record["request"]
            projected = {
                **record, "state": "succeeded", "cancel_requested": False,
                "started_at": "0" * 32, "finished_at": "0" * 32,
                "lease_id": "0" * 32, "reason": _REASONS["uncertain"],
                "artifact": {
                    "sha256": "0" * 64, "size": _ARTIFACT_SIZE_LIMIT,
                    "descriptor_sha256": "0" * 64,
                    "request_id": identifier, "request_sha256": record["request_sha256"],
                    "project": request["project"], "source": request["source"],
                    "platform": request["platform"],
                },
            }
        future["jobs"][identifier] = projected
    try:
        # Include the ledger's trailing newline in the existing byte ceiling.
        encode_document(future, maximum=MAX_STORE_BYTES - 1)
    except ValueError:
        raise ValueError("Build job store lacks space for lifecycle metadata") from None


@dataclass(frozen=True)
class _QueueSummary:
    identity: tuple[int, ...]
    schema: int
    draining: bool
    last_time: float
    has_running: bool
    queued: frozenset[tuple[str, str, str]]
    next_expiry: float | None


class BuildJobStore:
    """A bounded private queue with a single exclusive worker lease.

    ``path`` names a JSON state file inside an existing private directory owned
    by the effective UID. The stable sibling locks are ``<name>.lock`` for
    short state operations and ``<name>.worker.lock`` for a worker lifetime.
    """

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        clock: Callable[[], float] | None = None,
        queue_ttl_seconds: int = DEFAULT_QUEUE_TTL_SECONDS,
        max_queue_length: int = DEFAULT_MAX_QUEUE_LENGTH,
    ) -> None:
        raw_path = os.fspath(path)
        if not isinstance(raw_path, str):
            raise ValueError("Build state path must be text")
        validate_filesystem_path(raw_path, must_exist=False)
        self.path = os.path.abspath(raw_path)
        self.parent = os.path.dirname(self.path)
        self.name = os.path.basename(self.path)
        if not self.name or self.name in {".", ".."}:
            raise ValueError("Build state path must name a file")
        self.lock_name = self.name + ".lock"
        self.worker_lock_name = self.name + ".worker.lock"
        self.archive_name = self.name + ".archive.sqlite3"
        self.rotation_temp_name = self.name + ".rotation.tmp"
        if clock is not None and not callable(clock):
            raise ValueError("Build store clock must be callable")
        if type(queue_ttl_seconds) is not int or not 1 <= queue_ttl_seconds <= MAX_QUEUE_TTL_SECONDS:
            raise ValueError("Build queue TTL is outside supported limits")
        if type(max_queue_length) is not int or not 1 <= max_queue_length <= MAX_OPERATIONS:
            raise ValueError("Build queue length is outside supported limits")
        self._clock = time.time if clock is None else clock
        self.queue_ttl_seconds = queue_ttl_seconds
        self.max_queue_length = max_queue_length
        self._lease_authority = object()
        self._idle_summary: _QueueSummary | None = None
        self._check_parent()

    def _check_parent(self) -> None:
        with directory_fd(self.parent) as descriptor:
            self._check_parent_fd(descriptor)

    @staticmethod
    def _check_parent_fd(descriptor: int) -> None:
        info = os.fstat(descriptor)
        mode = stat.S_IMODE(info.st_mode)
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or mode & 0o077 or mode & 0o700 != 0o700):
            raise ValueError("Build store parent must be private and owned by the effective UID")

    @staticmethod
    def _check_private_file(descriptor: int, label: str) -> os.stat_result:
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
            raise ValueError(f"Build store {label} must be an owned regular 0600 file without links")
        return info

    @staticmethod
    def _check_named_file(parent_fd: int, name: str, label: str, *, required: bool) -> os.stat_result | None:
        try:
            info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            if required:
                raise ValueError(f"Build store {label} is missing") from None
            return None
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
            raise ValueError(f"Build store {label} must be an owned regular 0600 file without links")
        return info

    @staticmethod
    def _summary_for(state: dict[str, Any], info: os.stat_result) -> _QueueSummary:
        has_running = False
        queued: list[tuple[str, str, str]] = []
        min_expiry: float | None = None
        for record in state["jobs"].values():
            job_state = record["state"]
            if job_state == "running":
                has_running = True
            elif job_state == "queued":
                queued.append((record["request_id"], record["owner"], record["request_sha256"]))
                expires_at = record["expires_at"]
                if min_expiry is None or expires_at < min_expiry:
                    min_expiry = expires_at
        return _QueueSummary(file_identity(info), state["schema"], state["draining"],
                             state["last_time"], has_running, frozenset(queued), min_expiry)

    def _cached_idle_summary(self, parent_fd: int) -> _QueueSummary | None:
        summary = self._idle_summary
        if summary is None:
            return None
        current = self._check_named_file(parent_fd, self.name, "state", required=False)
        if current is None or file_identity(current) != summary.identity:
            self._idle_summary = None
            return None
        now = max(timestamp(self._clock(), "Build store clock"), summary.last_time)
        if summary.next_expiry is not None and now >= summary.next_expiry:
            return None
        if summary.schema == 2:
            check_archive_file(parent_fd, self.archive_name, required=True)
        return summary

    @contextmanager
    def _acquire_state_lock(self) -> Iterator[tuple[int, int, bytes]]:
        """Hold the short state lock and verify its initialization witness."""
        with directory_fd(self.parent) as parent_fd:
            self._check_parent_fd(parent_fd)
            flags = (os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
                     | getattr(os, "O_CLOEXEC", 0))
            try:
                lock_fd = os.open(self.lock_name, flags, 0o600, dir_fd=parent_fd)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise ValueError("Build store state lock must not be a symlink") from exc
                raise
            try:
                lock_info = self._check_private_file(lock_fd, "state lock")
                self._check_named_file(parent_fd, self.lock_name, "state lock", required=True)
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                self._check_parent_fd(parent_fd)
                current_lock = self._check_named_file(parent_fd, self.lock_name, "state lock", required=True)
                if current_lock is None or (current_lock.st_dev, current_lock.st_ino) != (
                        lock_info.st_dev, lock_info.st_ino):
                    raise ValueError("Build store state lock changed while opening")
                initialized = os.pread(lock_fd, len(_INITIALIZED) + 1, 0)
                if initialized not in (b"", _INITIALIZED):
                    raise ValueError("Build store initialization witness is invalid")
                yield parent_fd, lock_fd, initialized
            finally:
                os.close(lock_fd)

    def _load_or_init(self, parent_fd: int, lock_fd: int, initialized: bytes) -> dict[str, Any]:
        state = self._load(parent_fd, required=bool(initialized))
        if not initialized:
            # Persist an initial ledger before marking the stable lock.
            # Once acknowledged, losing the ledger cannot reset replay
            # protection or remove an interrupted running claim.
            self._save(parent_fd, state)
            if os.pwrite(lock_fd, _INITIALIZED, 0) != len(_INITIALIZED):
                raise OSError("Build store initialization witness is incomplete")
            os.fsync(lock_fd)
        return state

    @contextmanager
    def _locked(self) -> Iterator[tuple[dict[str, Any], int]]:
        """Hold the short state lock and yield its directory-anchored state."""
        with self._acquire_state_lock() as (parent_fd, lock_fd, initialized):
            state = self._load_or_init(parent_fd, lock_fd, initialized)
            yield state, parent_fd

    def _load(self, parent_fd: int, *, required: bool = False) -> dict[str, Any]:
        try:
            descriptor = os.open(
                self.name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0),
                dir_fd=parent_fd,
            )
        except FileNotFoundError:
            self._idle_summary = None
            if required:
                raise ValueError("Initialized build ledger is missing; restore it before continuing") from None
            return _empty_state()
        except OSError as exc:
            self._idle_summary = None
            if exc.errno == errno.ELOOP:
                raise ValueError("Build store state must not be a symlink") from exc
            raise
        try:
            info = self._check_private_file(descriptor, "state")
            with os.fdopen(descriptor, "rb") as stream:
                descriptor = -1
                raw = stream.read(MAX_STORE_BYTES + 1)
        finally:
            if descriptor >= 0:
                os.close(descriptor)
        if len(raw) > MAX_STORE_BYTES:
            self._idle_summary = None
            raise ValueError("Build store exceeds its 16 MiB byte limit")
        state = _validate_state(decode_document(raw, maximum=MAX_STORE_BYTES))
        if state["schema"] == 2:
            check_archive_file(parent_fd, self.archive_name, required=True)
        self._idle_summary = self._summary_for(state, info)
        return state

    def capacity_snapshot(self) -> tuple[dict[str, Any], int]:
        """Copy private validated state and encoded byte count without mutation.

        Trusted maintenance only. Requires an established exact state-lock
        witness and ledger; refuses contention without initializing, expiring,
        syncing or acquiring the worker lease. Call under the input lock when
        combining input and job accounting. The worker lock may not exist yet.
        """
        # Import at use time: input admission itself depends on this job store.
        from lib.builds.inputs import _private_root

        with _private_root(self.parent) as parent_fd:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
            descriptor = os.open(self.lock_name, flags, dir_fd=parent_fd)
            try:
                opened = self._check_private_file(descriptor, "state lock")
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise RuntimeError("Build job accounting is busy") from None
                current = self._check_named_file(parent_fd, self.lock_name, "state lock", required=True)
                if (current is None or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)
                        or opened.st_size != len(_INITIALIZED)
                        or os.pread(descriptor, len(_INITIALIZED) + 1, 0) != _INITIALIZED):
                    raise ValueError("Build store initialization witness is invalid")
                names = {self.name, self.lock_name, self.worker_lock_name,
                         self.archive_name, self.archive_name + "-journal", self.rotation_temp_name}
                with os.scandir(parent_fd) as entries:
                    for index, entry in enumerate(entries):
                        if index >= len(names) or entry.name not in names:
                            raise ValueError("Build store contains ambiguous accounting evidence")
                self._check_named_file(parent_fd, self.worker_lock_name, "worker lock", required=False)
                self._check_named_file(parent_fd, self.rotation_temp_name, "rotation temporary", required=False)
                check_archive_file(parent_fd, self.archive_name, required=False)
                check_archive_file(parent_fd, self.archive_name + "-journal", required=False)
                before = self._check_named_file(parent_fd, self.name, "state", required=True)
                state = self._load(parent_fd, required=True)
                if state["schema"] == 2:
                    with open_archive(parent_fd, self.archive_name, readonly=True) as database:
                        self._check_archive_checkpoint(database, state)
                after = self._check_named_file(parent_fd, self.name, "state", required=True)
                identity = lambda info: (info.st_dev, info.st_ino, info.st_size,
                                         info.st_mtime_ns, info.st_ctime_ns)
                if before is None or after is None or identity(before) != identity(after):
                    raise ValueError("Build store changed during capacity inspection")
                return state, before.st_size
            finally:
                os.close(descriptor)

    @contextmanager
    def _readonly_state(self, *, wait: bool = False) -> Iterator[dict[str, Any]]:
        """Read established job evidence without ledger initialization or repair."""
        # Import at use time: input admission itself depends on this job store.
        from lib.builds.inputs import _private_root

        with _private_root(self.parent) as parent_fd:
            try:
                descriptor = os.open(
                    self.lock_name,
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0),
                    dir_fd=parent_fd,
                )
            except FileNotFoundError:
                raise ValueError("Build store state lock is missing") from None
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise ValueError("Build store state lock must not be a symlink") from exc
                raise
            try:
                opened = self._check_private_file(descriptor, "state lock")
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise RuntimeError("Build job state is busy") from None
                current = self._check_named_file(parent_fd, self.lock_name, "state lock", required=True)
                if (current is None or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)
                        or opened.st_size != len(_INITIALIZED)
                        or os.pread(descriptor, len(_INITIALIZED) + 1, 0) != _INITIALIZED):
                    raise ValueError("Build store initialization witness is invalid")
                before = self._check_named_file(parent_fd, self.name, "state", required=True)
                state = self._load(parent_fd, required=True)
                after = self._check_named_file(parent_fd, self.name, "state", required=True)
                identity = lambda info: (info.st_dev, info.st_ino, info.st_size,
                                         info.st_mtime_ns, info.st_ctime_ns)
                if before is None or after is None or identity(before) != identity(after):
                    raise ValueError("Build store changed during read-only inspection")
                yield state
            finally:
                os.close(descriptor)

    def _save(self, parent_fd: int, state: dict[str, Any], *, rotation: bool = False) -> None:
        _validate_state(state)
        encoded = encode_document(state, maximum=MAX_STORE_BYTES - 1) + b"\n"
        if rotation:
            temporary = self.rotation_temp_name
            old = self._check_named_file(parent_fd, temporary, "rotation temporary", required=False)
            if old is not None:
                # The installed ledger is authoritative across a partial write.
                if old.st_size > MAX_STORE_BYTES:
                    raise ValueError("Build rotation temporary is oversized")
                os.unlink(temporary, dir_fd=parent_fd)
        else:
            temporary = f".{self.name}.{secrets.token_hex(16)}.tmp"
        self._idle_summary = None
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        descriptor = os.open(temporary, flags, 0o600, dir_fd=parent_fd)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                descriptor = -1
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            self._check_named_file(parent_fd, self.name, "state", required=False)
            os.replace(temporary, self.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            os.fsync(parent_fd)
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            try:
                os.unlink(temporary, dir_fd=parent_fd)
            except FileNotFoundError:
                pass

    def _now(self, state: dict[str, Any]) -> float:
        raw = timestamp(self._clock(), "Build store clock")
        return max(raw, state["last_time"])

    @staticmethod
    def _touch(state: dict[str, Any], now: float) -> None:
        state["last_time"] = max(state["last_time"], now)

    @staticmethod
    def _expire_queued(state: dict[str, Any], now: float) -> bool:
        changed = False
        for record in state["jobs"].values():
            if record["state"] == "queued" and now >= record["expires_at"]:
                record["state"] = "expired"
                record["finished_at"] = now
                record["reason"] = _REASONS["expired"]
                changed = True
        return changed

    @staticmethod
    def _public(record: dict[str, Any]) -> dict[str, Any]:
        request = record["request"]
        artifact = record["artifact"]
        return {
            "request_id": record["request_id"],
            "sequence": record["sequence"],
            "project": request["project"],
            "source": dict(request["source"]),
            "platform": dict(request["platform"]),
            "limits": dict(request["limits"]),
            "state": record["state"],
            "cancel_requested": record["cancel_requested"],
            "created_at": record["created_at"],
            "expires_at": record["expires_at"],
            "started_at": record["started_at"],
            "finished_at": record["finished_at"],
            "artifact": None if artifact is None else {
                **artifact,
                "source": dict(artifact["source"]),
                "platform": dict(artifact["platform"]),
            },
            "reason": record["reason"],
        }

    @staticmethod
    def _record(state: dict[str, Any], request_id: str) -> dict[str, Any]:
        try:
            return state["jobs"][request_id]
        except KeyError as exc:
            raise ValueError("Build job was not found") from exc

    def _owned_record(self, state: dict[str, Any], request_id: str, owner: str) -> dict[str, Any]:
        record = self._record(state, request_id)
        if record["owner"] != owner:
            raise PermissionError("Build job is not owned by this principal")
        return record

    def _read_archived(self, parent_fd: int, state: dict[str, Any], request_id: str,
                       *, readonly: bool = False) -> tuple | None:
        if state["schema"] == 1:
            return None
        with open_archive(parent_fd, self.archive_name, readonly=readonly) as database:
            self._check_archive_checkpoint(database, state)
            return database.execute(_ARCHIVE_ROW, (bytes.fromhex(request_id),)).fetchone()

    @staticmethod
    def _check_archive_checkpoint(database, state: dict[str, Any]) -> None:
        if state["schema"] == 2 and database.execute(
            "SELECT 1 FROM receipts WHERE request_id = ?", (bytes.fromhex(state["archive_checkpoint"]),),
        ).fetchone() is None:
            raise ValueError("Build job archive predates the live ledger; restore matching state")

    @staticmethod
    def _archived_receipt(row: tuple, request_id: str, owner: str, *,
                          digest: str | None = None, source_size: int | None = None) -> dict[str, Any]:
        if row[0] != owner:
            raise PermissionError("Build job is not owned by this principal")
        if (digest is not None and row[1] != bytes.fromhex(digest)
                or source_size is not None and row[2] != source_size):
            raise ValueError("Build request ID is already bound to different inputs")
        receipt = decode_document(row[4], maximum=_ARCHIVE_RECEIPT_BYTES)
        if (not isinstance(receipt, dict) or receipt.get("request_id") != request_id
                or receipt.get("state") not in _CERTAIN_TERMINAL):
            raise ValueError("Invalid archived build receipt")
        return receipt

    def _lookup_archived(self, request_id: str, *, admission: bool = False) -> tuple | None:
        """Observe archive evidence while the caller holds the input lock."""
        with directory_fd(self.parent) as parent_fd:
            self._check_parent_fd(parent_fd)
            if (self._check_named_file(parent_fd, self.name, "state", required=False) is None
                    and self._check_named_file(parent_fd, self.lock_name, "state lock", required=False) is None):
                return None
            with self._readonly_state(wait=admission) as state:
                return self._read_archived(parent_fd, state, request_id, readonly=not admission)

    def archived_request(self, request_id: str, *, intent_sha256: str | None = None) -> bool:
        row = self._lookup_archived(hexadecimal(request_id, "Request ID"))
        return row is not None and (intent_sha256 is None or row[3] == bytes.fromhex(intent_sha256))

    def replay_archived(self, request_id: str, *, owner: str, digest: str,
                        source_size: int) -> dict[str, Any] | None:
        request_id = hexadecimal(request_id, "Request ID")
        row = self._lookup_archived(request_id, admission=True)
        if row is not None:
            return self._archived_receipt(row, request_id, build_owner(owner),
                                          digest=hexadecimal(digest, "Request digest", SHA256_PATTERN),
                                          source_size=source_size)
        return None

    def archive_terminal(self, job: dict[str, Any], *, source_size: int, intent_sha256: str,
                         lease: WorkerLease) -> dict[str, str]:
        """Persist replay evidence and record an input removal pending fsync."""
        identifier = job["request_id"]
        rotation = {"request_id": identifier, "intent_sha256": intent_sha256}
        with self._lease_guard(lease), self._locked() as (state, parent_fd):
            if state.get("rotation") is not None or any(row["state"] == "running" for row in state["jobs"].values()):
                raise ValueError("Build history rotation requires a settled worker")
            if self._record(state, identifier) != job or job["state"] not in _CERTAIN_TERMINAL:
                raise ValueError("Build history rotation requires an exact terminal job")
            row = (job["owner"], bytes.fromhex(job["request_sha256"]), source_size, bytes.fromhex(intent_sha256),
                   encode_document(self._public(job), maximum=_ARCHIVE_RECEIPT_BYTES))
            with open_archive(parent_fd, self.archive_name, initialize=state["schema"] == 1) as database:
                with database:
                    self._check_archive_checkpoint(database, state)
                    key = bytes.fromhex(identifier)
                    database.execute("INSERT OR IGNORE INTO receipts VALUES (?, ?, ?, ?, ?, ?)", (key, *row))
                    existing = database.execute(_ARCHIVE_ROW, (key,)).fetchone()
                    if existing != row:
                        raise ValueError("Build job archive identity changed")
                os.fsync(parent_fd)
            state.update(schema=2, archive_checkpoint=identifier, rotation=rotation)
            del state["jobs"][identifier]
            self._save(parent_fd, state, rotation=True)
        return rotation

    def rotation_snapshot(self, *, lease: WorkerLease) -> dict[str, Any]:
        """Reconcile the archive journal and verify any pending input removal."""
        with self._lease_guard(lease), self._locked() as (state, parent_fd):
            rotation = state.get("rotation")
            if state["schema"] == 2:
                # Read-write open can recover SQLite's rollback journal after
                # a process death. Read-only capacity inspection cannot do so.
                with open_archive(parent_fd, self.archive_name) as database:
                    self._check_archive_checkpoint(database, state)
                    if rotation is not None:
                        row = database.execute(_ARCHIVE_ROW, (bytes.fromhex(rotation["request_id"]),)).fetchone()
                        if row is None or row[3] != bytes.fromhex(rotation["intent_sha256"]):
                            raise ValueError("Build history rotation lacks exact archive evidence")
                        os.fsync(parent_fd)
            return state

    def finish_rotation(self, rotation: dict[str, str], *, lease: WorkerLease) -> None:
        with self._lease_guard(lease), self._locked() as (state, parent_fd):
            if state.get("rotation") != rotation:
                raise ValueError("Build history rotation changed before completion")
            state["rotation"] = None
            self._save(parent_fd, state, rotation=True)

    def submit(self, request: object, *, owner: str) -> dict[str, Any]:
        """Durably admit a validated request or return its exact replay."""
        principal = build_owner(owner)
        job, digest = parse_build_request_with_digest(request)
        with self._locked() as (state, parent_fd):
            existing = state["jobs"].get(job["request_id"])
            if existing is not None:
                if existing["owner"] != principal:
                    raise PermissionError("Build request ID is already owned by another principal")
                if existing["request_sha256"] != digest:
                    raise ValueError("Build request ID is already bound to different inputs")
                now = self._now(state)
                if self._expire_queued(state, now):
                    self._touch(state, now)
                    self._save(parent_fd, state)
                return self._public(existing)

            archived = self._read_archived(parent_fd, state, job["request_id"])
            if archived is not None:
                return self._archived_receipt(archived, job["request_id"], principal, digest=digest)
            now = self._now(state)
            expired = self._expire_queued(state, now)
            if expired:
                self._touch(state, now)
                self._save(parent_fd, state)
            if state["draining"]:
                raise RuntimeError("Build host is draining and refuses new admissions")
            if len(state["jobs"]) >= MAX_OPERATIONS:
                raise ValueError("Build job store is full; retained operations cannot be pruned")
            queued = sum(record["state"] == "queued" for record in state["jobs"].values())
            if queued >= self.max_queue_length:
                raise ValueError("Build job queue is full")
            expiry = now + self.queue_ttl_seconds
            if not math.isfinite(expiry):
                raise ValueError("Build queue expiry is outside supported limits")
            sequence = state["last_sequence"] + 1
            record = {
                "request_id": job["request_id"],
                "owner": principal,
                "request_sha256": digest,
                "request": job,
                "sequence": sequence,
                "created_at": now,
                "expires_at": expiry,
                "state": "queued",
                "cancel_requested": False,
                "started_at": None,
                "finished_at": None,
                "lease_id": None,
                "artifact": None,
                "reason": None,
            }
            state["jobs"][job["request_id"]] = record
            state["last_sequence"] = sequence
            self._touch(state, now)
            _check_lifecycle_capacity(state)
            self._save(parent_fd, state)
            return self._public(record)

    def nested_queued_matches(self, candidates: list[tuple[str, str, str]]) -> set[str]:
        """Batch-check retained nested intents in one ledger read (or stat-cached skip)."""
        validated = [
            (
                hexadecimal(request_id, "Request ID"),
                build_owner(owner),
                hexadecimal(request_sha256, "Request digest", SHA256_PATTERN),
            )
            for request_id, owner, request_sha256 in candidates
        ]
        if not validated:
            return set()
        with self._acquire_state_lock() as (parent_fd, lock_fd, initialized):
            summary = self._cached_idle_summary(parent_fd) if initialized else None
            if summary is not None:
                return {identity[0] for identity in validated if identity in summary.queued}
            state = self._load_or_init(parent_fd, lock_fd, initialized)
            now = self._now(state)
            if self._expire_queued(state, now):
                self._touch(state, now)
                self._save(parent_fd, state)
            matched: set[str] = set()
            for rid, owner, sha in validated:
                record = state["jobs"].get(rid)
                if (record is not None and record["owner"] == owner
                        and record["request_sha256"] == sha and record["state"] == "queued"):
                    matched.add(rid)
            return matched

    def status(self, request_id: str, *, owner: str) -> dict[str, Any]:
        """Return detached, owner-scoped status without commands or env values."""
        request_id = hexadecimal(request_id, "Request ID")
        principal = build_owner(owner)
        with self._locked() as (state, parent_fd):
            if request_id not in state["jobs"]:
                archived = self._read_archived(parent_fd, state, request_id)
                if archived is not None:
                    return self._archived_receipt(archived, request_id, principal)
            record = self._owned_record(state, request_id, principal)
            now = self._now(state)
            if self._expire_queued(state, now):
                self._touch(state, now)
                self._save(parent_fd, state)
            return self._public(record)

    def read_for_retention(self, request_id: str, *, lease: WorkerLease) -> dict[str, Any]:
        """Return private evidence to trusted maintenance holding this worker lease.

        Copy established state under the short nonblocking state lock; callers
        must hash files after returning. This never initializes or repairs job
        evidence, expires jobs, changes drain state, or supplies a public API.
        """
        request_id = hexadecimal(request_id, "Request ID")
        with self._lease_guard(lease):
            with self._readonly_state() as state:
                return self._record(state, request_id)

    def replay_terminal(self, request: object, *, owner: str, expected_job_sha256: str) -> dict[str, Any]:
        """Return an existing exact certain-terminal receipt; never create work.

        Pruned input admission uses this short snapshot before consuming replay
        bytes. It neither expires queued work nor hashes files under state lock.
        """
        principal = build_owner(owner)
        job, digest = parse_build_request_with_digest(request)
        expected_job_sha256 = hexadecimal(expected_job_sha256, "Terminal job identity", SHA256_PATTERN)
        with self._readonly_state() as state:
            record = self._owned_record(state, job["request_id"], principal)
            if record["request_sha256"] != digest:
                raise ValueError("Build request ID is already bound to different inputs")
            if record["state"] not in {"succeeded", "failed", "cancelled", "expired"}:
                raise ValueError("Build input replay requires an existing certain terminal job")
            if hashlib.sha256(encode_document(record, maximum=MAX_STORE_BYTES)).hexdigest() != expected_job_sha256:
                raise ValueError("Build input replay terminal job identity changed")
            return self._public(record)

    def cancel(self, request_id: str, *, owner: str) -> dict[str, Any]:
        """Cancel queued work or set a cooperative flag on running work."""
        request_id = hexadecimal(request_id, "Request ID")
        principal = build_owner(owner)
        with self._locked() as (state, parent_fd):
            if request_id not in state["jobs"]:
                archived = self._read_archived(parent_fd, state, request_id)
                if archived is not None:
                    return self._archived_receipt(archived, request_id, principal)
            record = self._owned_record(state, request_id, principal)
            now = self._now(state)
            changed = self._expire_queued(state, now)
            if record["state"] == "queued":
                record["state"] = "cancelled"
                record["cancel_requested"] = True
                record["finished_at"] = now
                record["reason"] = _REASONS["cancelled"]
                changed = True
            elif record["state"] == "running" and not record["cancel_requested"]:
                record["cancel_requested"] = True
                changed = True
            if changed:
                self._touch(state, now)
                self._save(parent_fd, state)
            return self._public(record)

    def set_draining(self, draining: bool) -> bool:
        """Persist admission drain state; accepted queued jobs remain held."""
        if type(draining) is not bool:
            raise ValueError("Build drain state must be a boolean")
        with self._locked() as (state, parent_fd):
            now = self._now(state)
            changed = self._expire_queued(state, now)
            if state["draining"] != draining:
                state["draining"] = draining
                changed = True
            if changed:
                self._touch(state, now)
                self._save(parent_fd, state)
            return state["draining"]

    @contextmanager
    def worker(self) -> Iterator[WorkerLease]:
        """Yield the exclusive host worker lease until its context exits.

        Pass ``lease.fileno()`` to supervised subprocesses with ``pass_fds`` so
        descendants retain the slot if this process disappears. Lease methods
        remain restricted to the original trusted process.
        """
        with directory_fd(self.parent) as parent_fd:
            self._check_parent_fd(parent_fd)
            flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
            try:
                descriptor = os.open(self.worker_lock_name, flags, 0o600, dir_fd=parent_fd)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise ValueError("Build worker lock must not be a symlink") from exc
                raise
            try:
                info = self._check_private_file(descriptor, "worker lock")
                current = self._check_named_file(
                    parent_fd, self.worker_lock_name, "worker lock", required=True,
                )
                if current is None or (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
                    raise ValueError("Build worker lock changed while opening")
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise RuntimeError("Build worker slot is already leased") from exc
                os.set_inheritable(descriptor, True)
                lease = WorkerLease(
                    self, descriptor, secrets.token_hex(16), os.getpid(),
                    (info.st_dev, info.st_ino), self._lease_authority,
                )
                descriptor = -1
            finally:
                if descriptor >= 0:
                    os.close(descriptor)
        try:
            yield lease
        finally:
            with lease._use_lock:
                lease._active = False
                try:
                    os.close(lease._descriptor)
                except OSError:
                    pass

    @contextmanager
    def _lease_guard(self, lease: WorkerLease) -> Iterator[None]:
        if not isinstance(lease, WorkerLease) or lease._store is not self:
            raise PermissionError("Build worker API requires this store's active lease")
        with lease._use_lock:
            self._verify_lease(lease, mutation=True)
            yield

    def _verify_lease(self, lease: WorkerLease, *, mutation: bool) -> None:
        if (not lease._active or lease._authority is not self._lease_authority
                or (mutation and lease._pid != os.getpid())):
            raise PermissionError("Build worker lease is inactive or belongs to another process")
        try:
            info = self._check_private_file(lease._descriptor, "worker lease")
        except OSError as exc:
            raise PermissionError("Build worker lease descriptor is no longer open") from exc
        if (info.st_dev, info.st_ino) != lease._lock_identity:
            raise PermissionError("Build worker lease identity changed")
        with directory_fd(self.parent) as parent_fd:
            self._check_parent_fd(parent_fd)
            current = self._check_named_file(parent_fd, self.worker_lock_name, "worker lock", required=True)
            if current is None or (current.st_dev, current.st_ino) != lease._lock_identity:
                raise PermissionError("Build worker lease lock file changed")
        if mutation:
            try:
                fcntl.flock(lease._descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise PermissionError("Build worker lease no longer owns the host slot") from exc

    def _claim(self, lease: WorkerLease, *, request_id: str | None = None,
               owner: str | None = None, request_sha256: str | None = None,
               excluded_requests: frozenset[tuple[str, str, str]] = frozenset(),
               before_claim: Callable[[], None] | None = None) -> dict[str, Any] | None:
        if not isinstance(excluded_requests, frozenset) or len(excluded_requests) > MAX_OPERATIONS:
            raise ValueError("Invalid excluded build identities")
        for identity in excluded_requests:
            if not isinstance(identity, tuple) or len(identity) != 3:
                raise ValueError("Invalid excluded build identity")
            hexadecimal(identity[0], "Excluded request ID")
            build_owner(identity[1])
            hexadecimal(identity[2], "Excluded request digest", SHA256_PATTERN)
        selected = (request_id, owner, request_sha256)
        if any(value is not None for value in selected):
            request_id = hexadecimal(request_id, "Request ID")
            owner = build_owner(owner)
            request_sha256 = hexadecimal(request_sha256, "Request digest", SHA256_PATTERN)
        with self._lease_guard(lease):
            with self._acquire_state_lock() as (parent_fd, lock_fd, initialized):
                summary = self._cached_idle_summary(parent_fd) if initialized else None
                if summary is not None and not summary.has_running:
                    if summary.draining or not any(
                        identity not in excluded_requests
                        and (request_id is None or identity[0] == request_id)
                        for identity in summary.queued
                    ):
                        return None
                state = self._load_or_init(parent_fd, lock_fd, initialized)
                now = self._now(state)
                changed = self._expire_queued(state, now)
                running = next((record for record in state["jobs"].values()
                                if record["state"] == "running"), None)
                if changed:
                    self._touch(state, now)
                    self._save(parent_fd, state)
                if running is not None:
                    if running["lease_id"] == lease._token:
                        raise RuntimeError("This worker lease already has an active claim")
                    raise RuntimeError(
                        "An interrupted running build must be resolved with "
                        "recover_interrupted before another claim"
                    )
                if state["draining"]:
                    return None
                record = min(
                    (record for record in state["jobs"].values() if record["state"] == "queued"
                     and (record["request_id"], record["owner"], record["request_sha256"]) not in excluded_requests
                     and (request_id is None or record["request_id"] == request_id)),
                    key=lambda record: record["sequence"],
                    default=None,
                )
                if record is None:
                    return None
                if request_id is not None and (record["owner"] != owner or record["request_sha256"] != request_sha256):
                    raise PermissionError("Selected build does not match its authenticated lease")
                # Expiration was checked after loading the locked state, directly
                # before this durable running marker is written.
                if now >= record["expires_at"]:
                    record["state"] = "expired"
                    record["finished_at"] = now
                    record["reason"] = _REASONS["expired"]
                    self._touch(state, now)
                    self._save(parent_fd, state)
                    return None
                record["state"] = "running"
                record["started_at"] = now
                record["lease_id"] = lease._token
                self._touch(state, now)
                if before_claim is not None:
                    before_claim()
                self._save(parent_fd, state)
                return {
                    "request_id": record["request_id"],
                    "owner": record["owner"],
                    "sequence": record["sequence"],
                    "request": record["request"],
                }

    def _finish(
        self,
        lease: WorkerLease,
        request_id: str,
        *,
        outcome: str,
        work_stopped: bool,
        artifact: object | None,
    ) -> dict[str, Any]:
        request_id = hexadecimal(request_id, "Request ID")
        if not isinstance(outcome, str) or outcome not in {"succeeded", "failed", "cancelled", "uncertain"}:
            raise ValueError("Build outcome must be succeeded, failed, cancelled, or uncertain")
        if type(work_stopped) is not bool or not work_stopped:
            raise ValueError("Caller must verify all supervised build work has stopped")
        if outcome == "succeeded" and artifact is None:
            raise ValueError("A successful build requires an artifact")
        if outcome != "succeeded" and artifact is not None:
            raise ValueError("Failed, cancelled, and uncertain builds cannot retain artifacts")

        with self._lease_guard(lease):
            identity = None
            if outcome == "succeeded":
                with self._locked() as (state, parent_fd):
                    record = self._record(state, request_id)
                    self._require_active_claim(record, lease)
                    now = self._now(state)
                    if self._expire_queued(state, now):
                        self._touch(state, now)
                        self._save(parent_fd, state)
                    if record["cancel_requested"]:
                        raise ValueError("A cancellation-requested build cannot finish as succeeded")
                    request = record["request"]
                identity = _artifact_identity(artifact, request)

            with self._locked() as (state, parent_fd):
                record = self._record(state, request_id)
                self._require_active_claim(record, lease)
                now = self._now(state)
                self._expire_queued(state, now)
                if outcome == "succeeded" and record["cancel_requested"]:
                    raise ValueError("A cancellation-requested build cannot finish as succeeded")
                if outcome == "cancelled" and not record["cancel_requested"]:
                    raise ValueError(
                        "A running build can finish as cancelled only after cancellation is requested"
                    )
                record["state"] = outcome
                record["finished_at"] = now
                record["lease_id"] = None
                record["artifact"] = identity
                record["reason"] = _REASONS.get(outcome)
                self._touch(state, now)
                self._save(parent_fd, state)
                return self._public(record)

    @staticmethod
    def _require_active_claim(record: dict[str, Any], lease: WorkerLease) -> None:
        if record["state"] != "running" or record["lease_id"] != lease._token:
            raise PermissionError("Build request is not the active claim for this worker lease")

    def _recover_interrupted(
        self,
        lease: WorkerLease,
        request_id: str,
        *,
        cleanup: Callable[[str, dict[str, Any]], bool],
    ) -> dict[str, Any]:
        request_id = hexadecimal(request_id, "Request ID")
        if not callable(cleanup):
            raise ValueError("Recovery requires a trusted cleanup callback")
        with self._lease_guard(lease):
            with self._locked() as (state, parent_fd):
                record = self._record(state, request_id)
                if record["state"] != "running":
                    raise ValueError("Build request has no interrupted running claim")
                if record["lease_id"] == lease._token:
                    raise ValueError("The current worker lease cannot recover its own active claim")
                now = self._now(state)
                if self._expire_queued(state, now):
                    self._touch(state, now)
                    self._save(parent_fd, state)
                interrupted_lease = record["lease_id"]
                digest = record["request_sha256"]
                request = record["request"]
            verified = cleanup(request_id, request)
            if verified is not True:
                raise RuntimeError("Recovery cleanup did not verify that all supervised work stopped")
            with self._locked() as (state, parent_fd):
                record = self._record(state, request_id)
                if (record["state"] != "running" or record["lease_id"] != interrupted_lease
                        or record["request_sha256"] != digest):
                    raise RuntimeError("Interrupted build identity changed during cleanup")
                now = self._now(state)
                self._expire_queued(state, now)
                record["state"] = "uncertain"
                record["finished_at"] = now
                record["lease_id"] = None
                record["artifact"] = None
                record["reason"] = _REASONS["uncertain"]
                self._touch(state, now)
                self._save(parent_fd, state)
                return self._public(record)


class WorkerLease:
    """A capability yielded by :meth:`BuildJobStore.worker`.

    Only its original process can use mutating methods. The inheritable file
    descriptor exists so supervised descendants keep the host slot after an
    abrupt parent exit; descendants should receive only the descriptor.
    """

    __slots__ = (
        "_store", "_descriptor", "_token", "_pid", "_lock_identity",
        "_authority", "_active", "_use_lock",
    )

    def __init__(
        self,
        store: BuildJobStore,
        descriptor: int,
        token: str,
        pid: int,
        lock_identity: tuple[int, int],
        authority: object,
    ) -> None:
        self._store = store
        self._descriptor = descriptor
        self._token = token
        self._pid = pid
        self._lock_identity = lock_identity
        self._authority = authority
        self._active = True
        self._use_lock = threading.RLock()

    def fileno(self) -> int:
        """Return the inheritable descriptor for supervised child processes."""
        with self._use_lock:
            self._store._verify_lease(self, mutation=False)
            return self._descriptor

    def claim(self, *, request_id: str | None = None, owner: str | None = None,
              request_sha256: str | None = None,
              excluded_requests: frozenset[tuple[str, str, str]] = frozenset(),
              before_claim: Callable[[], None] | None = None) -> dict[str, Any] | None:
        """Claim oldest work, or one exact owner/digest-bound nested request.

        Run the optional capacity callback under the state lock just before
        saving a running claim. The callback must not enter the job store.
        """
        return self._store._claim(self, request_id=request_id, owner=owner, request_sha256=request_sha256,
                                  excluded_requests=excluded_requests, before_claim=before_claim)

    def finish(
        self,
        request_id: str,
        *,
        outcome: str,
        work_stopped: bool,
        artifact: object | None = None,
    ) -> dict[str, Any]:
        """Record a terminal outcome after the caller confirms all work stopped."""
        return self._store._finish(
            self, request_id, outcome=outcome, work_stopped=work_stopped, artifact=artifact,
        )

    def recover_interrupted(
        self,
        request_id: str,
        *,
        cleanup: Callable[[str, dict[str, Any]], bool],
    ) -> dict[str, Any]:
        """Verify caller-owned cleanup and permanently mark an old claim uncertain."""
        return self._store._recover_interrupted(self, request_id, cleanup=cleanup)
