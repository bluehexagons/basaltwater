"""Durable, bounded staging for externally built target artifacts.

The caller reserves a target admission before staging and remains responsible
for authentication, policy, deadlines, and activation. This store binds that
reservation to one verified immutable bundle without executing its contents.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, suppress
import errno
import fcntl
import hashlib
import os
import shutil
import stat
from typing import Any, BinaryIO

from lib.atomic_io import create_file_durable, rename_noreplace, storage_exhausted
from lib.builds.admission import DeploymentAdmissionStore
from lib.builds.artifacts import MAGIC, unpack_artifact
from lib.builds.protocol import (
    MAX_ARTIFACT_BYTES,
    MAX_DESCRIPTOR_BYTES,
    decode_document,
    encode_document,
    parse_build_request,
    request_digest,
)
from lib.builds.values import (
    ID_PATTERN,
    REVISION_PATTERN,
    SHA256_PATTERN,
    SLUG_PATTERN,
    bounded_integer,
    build_owner,
    hexadecimal,
)
from lib.validation import validate_filesystem_path


DEFAULT_MAX_RECORDS = 128
DEFAULT_MAX_BYTES = 64 * 1024**3
MAX_RECORDS = 4096
MAX_INTENT_BYTES = 2048
MAX_RETAINED_METADATA_BYTES = MAX_RECORDS * MAX_INTENT_BYTES
RETIRED_ARTIFACT_CHARGE = 4 * 4096
READ_CHUNK_BYTES = 64 * 1024
_LOCK_NAME = ".build-target-artifacts.lock"
_INITIALIZED_NAME = ".build-target-artifacts.initialized"
_WITNESS = b"basaltwater-build-target-artifacts-v1\n"
_UNCERTAIN_CONTENT = b"target-artifact-staging-uncertain-v1\n"
_INTENT_FIELDS = frozenset({
    "schema", "operation_id", "owner", "application", "generation", "request_id",
    "request_sha256", "source", "bindings_sha256", "artifact_sha256", "artifact_size",
    "expanded_limit", "reservation_bytes",
})
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)


class TargetArtifactCapacityError(ValueError):
    """Staging exceeds the target's retained-artifact capacity."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def _application(value: object) -> str:
    if not isinstance(value, str) or SLUG_PATTERN.fullmatch(value) is None:
        raise ValueError("Application must be a lowercase slug")
    return value


def _identity(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev, info.st_ino, info.st_uid, info.st_nlink, info.st_mode,
        info.st_size, info.st_mtime_ns, info.st_ctime_ns,
    )


def _check_regular(
    info: os.stat_result,
    label: str,
    *,
    modes: frozenset[int],
    max_size: int | None = None,
    exact_size: int | None = None,
) -> None:
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) not in modes):
        raise ValueError(f"Target artifact {label} must be a private, unlinked regular file")
    if exact_size is not None and info.st_size != exact_size:
        raise ValueError(f"Target artifact {label} has an unexpected size")
    if max_size is not None and not 0 <= info.st_size <= max_size:
        raise ValueError(f"Target artifact {label} exceeds its retained size")


@contextmanager
def _private_root(path: str) -> Iterator[int]:
    """Open a canonical private root and require protected rename ancestry."""
    try:
        validate_filesystem_path(path, must_exist=True)
    except ValueError:
        raise ValueError("Target artifact root is not a safe existing path") from None
    if (not os.path.isabs(path) or os.path.normpath(path) != path or path == "/"
            or any(char.isspace() for char in path) or any(char in path for char in "%:")):
        raise ValueError("Target artifact root must be a canonical absolute path")

    trusted_owners = {0, os.geteuid()}
    descriptor = os.open("/", _DIRECTORY)
    try:
        parent_info = os.fstat(descriptor)
        if not stat.S_ISDIR(parent_info.st_mode) or parent_info.st_uid not in trusted_owners:
            raise ValueError("Target artifact root has an untrusted ancestor")
        for part in path.split("/")[1:]:
            try:
                child = os.open(part, _DIRECTORY, dir_fd=descriptor)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError("Target artifact root contains a symlink") from exc
                raise
            try:
                info = os.fstat(child)
                if not stat.S_ISDIR(info.st_mode) or info.st_uid not in trusted_owners:
                    raise ValueError("Target artifact root has an untrusted ancestor")
                if stat.S_IMODE(parent_info.st_mode) & 0o022:
                    sticky_protection = (
                        parent_info.st_mode & stat.S_ISVTX
                        and parent_info.st_uid in trusted_owners
                        and info.st_uid in trusted_owners
                    )
                    if not sticky_protection:
                        raise ValueError("Target artifact root has a renameable ancestor")
            except BaseException:
                os.close(child)
                raise
            os.close(descriptor)
            descriptor = child
            parent_info = info

        root_info = os.fstat(descriptor)
        if root_info.st_uid != os.geteuid() or stat.S_IMODE(root_info.st_mode) != 0o700:
            raise ValueError("Target artifact root must be effective-UID-owned mode 0700")
        yield descriptor
    finally:
        os.close(descriptor)


def _write_all(descriptor: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(descriptor, view)
        if written <= 0:
            raise OSError("Target artifact write made no progress")
        view = view[written:]


class BuildTargetArtifactStore:
    """Durable target staging with immutable per-admission artifact binding.

    ``root`` must already be an effective-UID-owned private ``0700`` directory.
    A complete artifact is acknowledged only after its intent, bytes, and ready
    marker have been synced. A short upload can continue only from an exact
    replay of its prefix. Caller authentication, authorization, and stream
    deadlines remain outside this class.
    """

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        max_records: int = DEFAULT_MAX_RECORDS,
        max_bytes: int = DEFAULT_MAX_BYTES,
    ) -> None:
        raw_root = os.fspath(root)
        if not isinstance(raw_root, str):
            raise ValueError("Target artifact root must be text")
        if type(max_records) is not int or not 1 <= max_records <= MAX_RECORDS:
            raise ValueError("Target artifact record limit is outside supported bounds")
        if type(max_bytes) is not int or not 1 <= max_bytes <= 2**63 - 1:
            raise ValueError("Target artifact byte limit is outside supported bounds")
        self.root = raw_root
        self.max_records = max_records
        self.max_bytes = max_bytes
        with _private_root(self.root):
            pass

    @contextmanager
    def _locked(self, *, initialize: bool = True) -> Iterator[int]:
        """Hold the stable root lock and verify its durable initialization witness."""
        with _private_root(self.root) as root_fd:
            flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
            try:
                lock_fd = os.open(
                    _LOCK_NAME, flags | (os.O_CREAT | os.O_EXCL if initialize else 0), 0o600, dir_fd=root_fd,
                )
                if initialize:
                    os.fchmod(lock_fd, 0o600)
                    os.fsync(lock_fd)
                    os.fsync(root_fd)
            except FileExistsError:
                lock_fd = os.open(_LOCK_NAME, flags, dir_fd=root_fd)
            try:
                lock_info = os.fstat(lock_fd)
                _check_regular(lock_info, "store lock", modes=frozenset({0o600}))
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise RuntimeError("Target artifact store is busy") from exc
                named = os.stat(_LOCK_NAME, dir_fd=root_fd, follow_symlinks=False)
                _check_regular(named, "store lock", modes=frozenset({0o600}))
                if _identity(named) != _identity(lock_info):
                    raise ValueError("Target artifact stable lock changed while opening")
                if not initialize:
                    # Missing witnesses are a refusal, never repaired by a
                    # preview or collector. Normal staging owns initialization.
                    self._read_fixed(root_fd, _INITIALIZED_NAME, "initialization witness", modes=frozenset({0o600}))
                self._initialize_lock(root_fd, lock_fd)
                yield root_fd
            finally:
                os.close(lock_fd)

    def _initialize_lock(self, root_fd: int, lock_fd: int) -> None:
        marker_info = None
        try:
            marker_info = os.stat(_INITIALIZED_NAME, dir_fd=root_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        lock_bytes = os.pread(lock_fd, len(_WITNESS) + 1, 0)
        if marker_info is not None:
            _check_regular(marker_info, "initialization witness", modes=frozenset({0o600}))
            marker_fd = os.open(_INITIALIZED_NAME, _READ, dir_fd=root_fd)
            try:
                opened = os.fstat(marker_fd)
                _check_regular(opened, "initialization witness", modes=frozenset({0o600}))
                if (_identity(marker_info) != _identity(opened)
                        or os.read(marker_fd, len(_WITNESS) + 1) != _WITNESS
                        or lock_bytes != _WITNESS):
                    raise ValueError("Target artifact initialization witness is invalid")
            finally:
                os.close(marker_fd)
            return

        if lock_bytes not in (b"", _WITNESS):
            raise ValueError("Target artifact stable lock witness is corrupt")
        if set(os.listdir(root_fd)) - {_LOCK_NAME}:
            raise ValueError("Target artifact initialization witness is missing with retained data")
        if lock_bytes == b"":
            if os.pwrite(lock_fd, _WITNESS, 0) != len(_WITNESS):
                raise OSError("Target artifact stable lock witness write was incomplete")
            os.fsync(lock_fd)
        create_file_durable(_INITIALIZED_NAME, _WITNESS, dir_fd=root_fd)

    @staticmethod
    def _reservation(artifact_size: int, expanded_limit: int) -> int:
        return artifact_size + expanded_limit + MAX_DESCRIPTOR_BYTES + MAX_INTENT_BYTES

    @classmethod
    def _validate_intent(cls, value: object, *, operation_id: str) -> dict[str, Any]:
        if not isinstance(value, dict) or set(value) != _INTENT_FIELDS:
            raise ValueError("Target artifact store contains an invalid staging intent")
        if type(value["schema"]) is not int or value["schema"] != 1:
            raise ValueError("Target artifact intent has an unsupported schema")
        actual_id = hexadecimal(value["operation_id"], "Operation ID")
        if actual_id != operation_id:
            raise ValueError("Target artifact intent filename does not match its operation ID")
        principal = build_owner(value["owner"])
        application = _application(value["application"])
        generation = bounded_integer(value["generation"], 1, 2**63 - 1, "Generation")
        request_id = hexadecimal(value["request_id"], "Request ID")
        if request_id == operation_id:
            raise ValueError("Admission operation ID must differ from the build request ID")
        request_sha256 = hexadecimal(value["request_sha256"], "Request digest", SHA256_PATTERN)
        source = value["source"]
        if not isinstance(source, dict) or set(source) != {
            "revision", "snapshot_sha256", "manifest_sha256",
        }:
            raise ValueError("Target artifact intent source identity is invalid")
        revision = source["revision"]
        if not isinstance(revision, str) or REVISION_PATTERN.fullmatch(revision) is None:
            raise ValueError("Target artifact intent source revision is invalid")
        clean_source = {
            "revision": revision,
            "snapshot_sha256": hexadecimal(source["snapshot_sha256"], "Source digest", SHA256_PATTERN),
            "manifest_sha256": hexadecimal(source["manifest_sha256"], "Manifest digest", SHA256_PATTERN),
        }
        bindings_sha256 = hexadecimal(value["bindings_sha256"], "Bindings digest", SHA256_PATTERN)
        artifact_sha256 = hexadecimal(value["artifact_sha256"], "Artifact digest", SHA256_PATTERN)
        artifact_size = bounded_integer(value["artifact_size"], 1, 2**63 - 1, "Artifact size")
        expanded_limit = bounded_integer(value["expanded_limit"], 1, MAX_ARTIFACT_BYTES, "Expanded verification limit")
        reservation = bounded_integer(value["reservation_bytes"], 1, 2**63 - 1, "Retention reservation")
        if reservation != cls._reservation(artifact_size, expanded_limit):
            raise ValueError("Target artifact intent has an incomplete retention reservation")
        if artifact_size > len(MAGIC) + 8 + MAX_DESCRIPTOR_BYTES + expanded_limit:
            raise ValueError("Target artifact intent exceeds its bounded wire size")
        return {
            "schema": 1,
            "operation_id": actual_id,
            "owner": principal,
            "application": application,
            "generation": generation,
            "request_id": request_id,
            "request_sha256": request_sha256,
            "source": clean_source,
            "bindings_sha256": bindings_sha256,
            "artifact_sha256": artifact_sha256,
            "artifact_size": artifact_size,
            "expanded_limit": expanded_limit,
            "reservation_bytes": reservation,
        }

    @staticmethod
    def _entry_name(operation_id: str, suffix: str) -> str:
        return operation_id + suffix

    def _read_intent(self, root_fd: int, operation_id: str) -> tuple[dict[str, Any], int]:
        name = self._entry_name(operation_id, ".intent.json")
        named = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
        _check_regular(named, "intent", modes=frozenset({0o600}), max_size=MAX_INTENT_BYTES)
        descriptor = os.open(name, _READ, dir_fd=root_fd)
        try:
            before = os.fstat(descriptor)
            _check_regular(before, "intent", modes=frozenset({0o600}), max_size=MAX_INTENT_BYTES)
            if _identity(named) != _identity(before):
                raise ValueError("Target artifact intent changed while opening")
            chunks = []
            total = 0
            while total <= MAX_INTENT_BYTES:
                chunk = os.read(descriptor, min(READ_CHUNK_BYTES, MAX_INTENT_BYTES + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            raw = b"".join(chunks)
            after = os.fstat(descriptor)
            named_after = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
            if _identity(before) != _identity(after) or _identity(before) != _identity(named_after):
                raise ValueError("Target artifact intent changed while reading")
            if len(raw) > MAX_INTENT_BYTES:
                raise ValueError("Target artifact intent exceeds its encoded-size limit")
            record = self._validate_intent(
                decode_document(raw, maximum=MAX_INTENT_BYTES), operation_id=operation_id,
            )
            if encode_document(record, maximum=MAX_INTENT_BYTES) != raw:
                raise ValueError("Target artifact intent is not canonically encoded")
            return record, len(raw)
        finally:
            os.close(descriptor)

    def _read_fixed(self, root_fd: int, name: str, label: str, *, modes: frozenset[int]) -> bytes:
        named = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
        _check_regular(named, label, modes=modes, max_size=MAX_INTENT_BYTES)
        descriptor = os.open(name, _READ, dir_fd=root_fd)
        try:
            before = os.fstat(descriptor)
            _check_regular(before, label, modes=modes, max_size=MAX_INTENT_BYTES)
            if _identity(named) != _identity(before):
                raise ValueError(f"Target artifact {label} changed while opening")
            raw = bytearray()
            while len(raw) <= MAX_INTENT_BYTES:
                chunk = os.read(descriptor, min(READ_CHUNK_BYTES, MAX_INTENT_BYTES + 1 - len(raw)))
                if not chunk:
                    break
                raw.extend(chunk)
            after = os.fstat(descriptor)
            named_after = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
            if _identity(before) != _identity(after) or _identity(before) != _identity(named_after):
                raise ValueError(f"Target artifact {label} changed while reading")
            if len(raw) > MAX_INTENT_BYTES:
                raise ValueError(f"Target artifact {label} exceeds its size limit")
            return bytes(raw)
        finally:
            os.close(descriptor)

    def _readiness(self, record: dict[str, Any]) -> bytes:
        return encode_document({
            "schema": 1,
            "operation_id": record["operation_id"],
            "request_sha256": record["request_sha256"],
            "artifact_sha256": record["artifact_sha256"],
            "artifact_size": record["artifact_size"],
        }, maximum=MAX_INTENT_BYTES)

    def _scan(self, root_fd: int) -> tuple[dict[str, tuple[dict[str, Any], int, set[str]]], int, int]:
        names = set(os.listdir(root_fd))
        allowed = {_LOCK_NAME, _INITIALIZED_NAME}
        suffixes = (".intent.json", ".part", ".bundle", ".ready", ".verify", ".uncertain", ".retiring", ".retired")
        entries: dict[str, set[str]] = {}
        for name in names:
            if name in allowed:
                continue
            matched = False
            for suffix in suffixes:
                if name.endswith(suffix):
                    operation_id = name[:-len(suffix)]
                    if ID_PATTERN.fullmatch(operation_id) is not None:
                        entries.setdefault(operation_id, set()).add(suffix)
                        matched = True
                        break
            if not matched:
                raise ValueError("Target artifact root contains an unrecognized retained entry")
        for operation_id, suffix_set in entries.items():
            if ".intent.json" not in suffix_set:
                raise ValueError("Target artifact data exists without its durable intent")
            if ".bundle" in suffix_set and ".part" in suffix_set:
                raise ValueError("Target artifact has conflicting partial and published evidence")
            retiring = bool(suffix_set & {".retiring", ".retired"})
            if retiring and (suffix_set & {".part", ".verify", ".uncertain"}
                             or ".ready" not in suffix_set or ".retiring" not in suffix_set
                             or ".retired" in suffix_set and ".bundle" in suffix_set):
                raise ValueError("Target artifact retirement has conflicting evidence")
            if ".ready" in suffix_set and (".bundle" not in suffix_set and not retiring
                                             or ".part" in suffix_set):
                raise ValueError("Target artifact ready marker has ambiguous bundle evidence")
            for suffix in suffix_set - {".intent.json", ".verify"}:
                name = self._entry_name(operation_id, suffix)
                named = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
                if suffix == ".bundle":
                    _check_regular(named, "published bundle", modes=frozenset({0o400}))
                elif suffix == ".part":
                    _check_regular(named, "partial bundle", modes=frozenset({0o400, 0o600}))
                else:
                    _check_regular(named, "staging marker", modes=frozenset({0o400, 0o600}),
                                   max_size=MAX_INTENT_BYTES)
            if ".verify" in suffix_set:
                name = self._entry_name(operation_id, ".verify")
                info = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
                if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                        or stat.S_IMODE(info.st_mode) != 0o700):
                    raise ValueError("Target artifact verification tree is unsafe")
        if len(entries) > MAX_RECORDS:
            raise TargetArtifactCapacityError(
                "artifact_record_limit", "Target artifact store exceeds its replay history limit",
            )
        if sum(".retired" not in suffixes for suffixes in entries.values()) > self.max_records:
            raise TargetArtifactCapacityError(
                "artifact_record_limit", "Target artifact store exceeds its retained payload record limit",
            )

        records: dict[str, tuple[dict[str, Any], int, set[str]]] = {}
        reserved = 0
        metadata_bytes = 0
        for operation_id in sorted(entries):
            record, encoded_size = self._read_intent(root_fd, operation_id)
            suffix_set = entries[operation_id]
            for suffix in suffix_set & {".retiring", ".retired"}:
                marker = self._read_fixed(root_fd, self._entry_name(operation_id, suffix),
                                          "retirement marker", modes=frozenset({0o600}))
                if marker != self._readiness(record):
                    raise ValueError("Target artifact retirement differs from its intent")
            if ".ready" in suffix_set:
                marker = self._read_fixed(
                    root_fd, self._entry_name(operation_id, ".ready"), "ready marker",
                    modes=frozenset({0o400, 0o600}),
                )
                if marker != self._readiness(record):
                    raise ValueError("Target artifact ready marker does not match its intent")
            if ".uncertain" in suffix_set:
                marker = self._read_fixed(
                    root_fd, self._entry_name(operation_id, ".uncertain"), "uncertainty marker",
                    modes=frozenset({0o400, 0o600}),
                )
                if marker != _UNCERTAIN_CONTENT:
                    raise ValueError("Target artifact uncertainty marker is invalid")
            payload = suffix_set & {".part", ".bundle"}
            for suffix in payload:
                info = os.stat(self._entry_name(operation_id, suffix), dir_fd=root_fd,
                               follow_symlinks=False)
                if suffix == ".bundle":
                    _check_regular(info, "published bundle", modes=frozenset({0o400}),
                                   exact_size=record["artifact_size"])
                else:
                    _check_regular(info, "partial bundle", modes=frozenset({0o400, 0o600}),
                                   max_size=record["artifact_size"])
            records[operation_id] = record, encoded_size, suffix_set
            reserved += RETIRED_ARTIFACT_CHARGE if ".retired" in suffix_set else record["reservation_bytes"]
            metadata_bytes += encoded_size
        if reserved > self.max_bytes:
            raise TargetArtifactCapacityError(
                "artifact_byte_limit", "Target artifact store exceeds its retained byte reservation",
            )
        if metadata_bytes > MAX_RETAINED_METADATA_BYTES:
            raise TargetArtifactCapacityError(
                "artifact_record_limit", "Target artifact store exceeds its retained metadata bound",
            )
        return records, reserved, metadata_bytes

    def retire_bundle(self, operation_id: str, *, expected_revision: str | None = None) -> dict:
        """Inspect or relinquish one superseded bundle, retaining replay evidence.

        Trusted local callers MUST own exclusive target maintenance and admission
        state, prove this completed operation is superseded by an installed newer
        release, and exclude activation/refresh/setup recovery. No transport
        dispatcher exposes this primitive. Revision binds immutable intent;
        exact retries finish only their recorded retirement.
        """
        operation_id = hexadecimal(operation_id, "Operation ID")
        if expected_revision is not None:
            hexadecimal(expected_revision, "Retirement revision", SHA256_PATTERN)
        with self._locked(initialize=False) as root_fd:
            records, _, _ = self._scan(root_fd)
            record, _, suffixes = records[operation_id]
            revision = hashlib.sha256(encode_document(record)).hexdigest()
            retired = ".retired" in suffixes
            pending = ".retiring" in suffixes
            if not retired and not pending and suffixes - {".verify"} != {".intent.json", ".ready", ".bundle"}:
                raise ValueError("Only complete published bundles can be retired")
            report = dict(operation_id=operation_id, revision=revision,
                          status="retired" if retired else "pending" if pending else "eligible",
                          path=os.path.join(self.root, operation_id + ".bundle"),
                          owner_uid=os.geteuid(), logical_bytes=record["artifact_size"],
                          allocated_bytes=0)
            if ".bundle" in suffixes:
                identity = self._verify_file(root_fd, record, ".bundle")
                info = os.stat(operation_id + ".bundle", dir_fd=root_fd, follow_symlinks=False)
                report["allocated_bytes"] = info.st_blocks * 512
            if expected_revision is None:
                return report
            if expected_revision != revision:
                raise ValueError("Target retirement revision changed")
            if not retired:
                if not pending:
                    self._remove_verification(root_fd, operation_id)
                    self._create_file(root_fd, operation_id + ".retiring", self._readiness(record), "retirement intent")
                if ".bundle" in suffixes:
                    named = os.stat(operation_id + ".bundle", dir_fd=root_fd, follow_symlinks=False)
                    if _identity(named) != identity:
                        raise ValueError("Target bundle changed before retirement")
                    os.unlink(operation_id + ".bundle", dir_fd=root_fd)
                os.fsync(root_fd)
                self._create_file(root_fd, operation_id + ".retired", self._readiness(record), "retirement completion")
            os.fsync(root_fd)
            return report | {"status": "retired"}

    def _create_file(self, root_fd: int, name: str, content: bytes, label: str) -> None:
        create_file_durable(name, content, dir_fd=root_fd)
        _check_regular(os.stat(name, dir_fd=root_fd, follow_symlinks=False), label,
                       modes=frozenset({0o600}), exact_size=len(content))

    def _create_intent(self, root_fd: int, record: dict[str, Any]) -> None:
        encoded = encode_document(record, maximum=MAX_INTENT_BYTES)
        if len(encoded) > MAX_INTENT_BYTES:
            raise ValueError("Target artifact intent exceeds its encoded-size limit")
        self._create_file(
            root_fd, self._entry_name(record["operation_id"], ".intent.json"), encoded,
            "new intent",
        )

    @staticmethod
    def _read_chunk(source: BinaryIO, maximum: int) -> bytes:
        chunk = source.read(maximum)
        if not isinstance(chunk, bytes) or len(chunk) > maximum:
            raise ValueError("Target artifact stream exceeded its bounded binary read")
        return chunk

    def _seal_part(self, descriptor: int) -> None:
        os.fsync(descriptor)
        os.fchmod(descriptor, 0o400)
        os.fsync(descriptor)

    @staticmethod
    def _sync_after_rename(root_fd: int) -> None:
        """Persist the no-replace bundle publication before marking it ready."""
        os.fsync(root_fd)

    def _resume_part(
        self, root_fd: int, name: str, size: int, source: BinaryIO, digest: Any,
    ) -> tuple[int, int]:
        """Match a full retransmission against the retained prefix under the store lock."""
        reader = os.open(name, _READ, dir_fd=root_fd)
        try:
            before = os.fstat(reader)
            _check_regular(before, "partial bundle", modes=frozenset({0o400, 0o600}), max_size=size)
            if before.st_size == size:
                # Includes digest, trailing-data and verification failures.
                raise ValueError("Incomplete or ambiguous target artifact evidence is retained")
            offset = 0
            while offset < before.st_size:
                chunk = self._read_chunk(source, min(READ_CHUNK_BYTES, before.st_size - offset))
                if not chunk or chunk != os.read(reader, len(chunk)):
                    raise ValueError("Target artifact retry does not match the retained prefix")
                digest.update(chunk)
                offset += len(chunk)
            named = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
            if _identity(before) != _identity(named) or _identity(before) != _identity(os.fstat(reader)):
                raise ValueError("Target artifact prefix changed during retry")
            os.fchmod(reader, 0o600)
            writer = os.open(name, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root_fd)
            try:
                if _identity(os.fstat(reader)) != _identity(os.fstat(writer)):
                    raise ValueError("Target artifact prefix changed before append")
                return writer, size - offset
            except BaseException:
                os.close(writer)
                raise
        finally:
            os.close(reader)

    def _write_part(
        self,
        root_fd: int,
        record: dict[str, Any],
        source: BinaryIO,
        *,
        resume: bool,
    ) -> None:
        operation_id = record["operation_id"]
        name = self._entry_name(operation_id, ".part")
        digest = hashlib.sha256()
        remaining = record["artifact_size"]
        if resume:
            descriptor, remaining = self._resume_part(root_fd, name, remaining, source, digest)
        else:
            descriptor = os.open(
                name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                0o600,
                dir_fd=root_fd,
            )
        try:
            os.fchmod(descriptor, 0o600)
            os.fsync(root_fd)
            try:
                while remaining:
                    chunk = self._read_chunk(source, min(READ_CHUNK_BYTES, remaining))
                    if not chunk:
                        raise ValueError("Target artifact stream ended before its declared size")
                    _write_all(descriptor, chunk)
                    digest.update(chunk)
                    remaining -= len(chunk)
                trailing = self._read_chunk(source, 1)
                self._seal_part(descriptor)
                if trailing:
                    raise ValueError("Target artifact stream contains trailing bytes")
                if digest.hexdigest() != record["artifact_sha256"]:
                    raise ValueError("Target artifact stream does not match its pinned digest")
                _check_regular(
                    os.fstat(descriptor), "completed partial bundle", modes=frozenset({0o400}),
                    exact_size=record["artifact_size"],
                )
            except BaseException:
                try:
                    self._seal_part(descriptor)
                except BaseException:
                    pass
                raise
        finally:
            os.close(descriptor)

    def _consume_replay(self, source: BinaryIO, record: dict[str, Any]) -> None:
        digest = hashlib.sha256()
        remaining = record["artifact_size"]
        while remaining:
            chunk = self._read_chunk(source, min(READ_CHUNK_BYTES, remaining))
            if not chunk:
                raise ValueError("Target artifact replay stream ended before its declared size")
            digest.update(chunk)
            remaining -= len(chunk)
        if self._read_chunk(source, 1):
            raise ValueError("Target artifact replay stream contains trailing bytes")
        if digest.hexdigest() != record["artifact_sha256"]:
            raise ValueError("Target artifact replay stream does not match its pinned digest")

    def _verify_file(self, root_fd: int, record: dict[str, Any], suffix: str) -> tuple[int, ...]:
        name = self._entry_name(record["operation_id"], suffix)
        named_before = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
        _check_regular(named_before, "bundle", modes=frozenset({0o400}),
                       exact_size=record["artifact_size"])
        descriptor = os.open(name, _READ, dir_fd=root_fd)
        try:
            before = os.fstat(descriptor)
            _check_regular(before, "bundle", modes=frozenset({0o400}),
                           exact_size=record["artifact_size"])
            if _identity(before) != _identity(named_before):
                raise ValueError("Target artifact bundle changed while opening")
            digest = hashlib.sha256()
            total = 0
            while True:
                chunk = os.read(descriptor, READ_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > record["artifact_size"]:
                    raise ValueError("Target artifact bundle exceeds its retained size")
                digest.update(chunk)
            after = os.fstat(descriptor)
            named_after = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
            if (_identity(before) != _identity(after)
                    or _identity(before) != _identity(named_after)):
                raise ValueError("Target artifact bundle changed while verifying")
            if total != record["artifact_size"] or digest.hexdigest() != record["artifact_sha256"]:
                raise ValueError("Target artifact bundle does not match its retained digest")
            return _identity(after)
        finally:
            os.close(descriptor)

    def _verify_with_unpack(
        self,
        root_fd: int,
        record: dict[str, Any],
        request: dict[str, Any],
        suffix: str,
    ) -> None:
        operation_id = record["operation_id"]
        verification_name = self._entry_name(operation_id, ".verify")
        replay = suffix == ".bundle"
        if replay:
            # The retained bundle is the evidence. Its unpacked copy is only
            # scratch, and an interrupted replay can leave one behind.
            self._remove_verification(root_fd, operation_id)
        os.mkdir(verification_name, mode=0o700, dir_fd=root_fd)
        verification_fd = os.open(verification_name, _DIRECTORY, dir_fd=root_fd)
        try:
            verification_info = os.fstat(verification_fd)
            if (verification_info.st_uid != os.geteuid()
                    or stat.S_IMODE(verification_info.st_mode) != 0o700):
                raise ValueError("Target artifact verification tree is unsafe")
            os.fsync(root_fd)
        finally:
            os.close(verification_fd)
        bundle_path = os.path.join(self.root, self._entry_name(operation_id, suffix))
        destination = os.path.join(self.root, verification_name, "verified")
        try:
            unpack_artifact(
                bundle_path,
                request,
                destination,
                expected_sha256=record["artifact_sha256"],
            )
        except BaseException:
            if replay:
                with suppress(OSError):
                    self._remove_verification(root_fd, operation_id)
            raise
        self._remove_verification(root_fd, operation_id)

    def _remove_verification(self, root_fd: int, operation_id: str) -> None:
        """Remove an unpacked copy while holding the store lock."""
        with suppress(FileNotFoundError):
            shutil.rmtree(self._entry_name(operation_id, ".verify"), dir_fd=root_fd)
            os.fsync(root_fd)

    def _withdraw(self, root_fd: int, operation_id: str) -> None:
        """Undo an unacknowledged stage that ran out of space.

        Its payload may hold the last free space, and the same operation must
        be able to stage again once there is room. The intent goes last, so an
        interruption leaves incomplete evidence for this operation only.
        """
        with suppress(OSError):
            self._remove_verification(root_fd, operation_id)
            for suffix in (".ready", ".uncertain", ".part", ".bundle", ".intent.json"):
                with suppress(FileNotFoundError):
                    os.unlink(self._entry_name(operation_id, suffix), dir_fd=root_fd)
            os.fsync(root_fd)

    def _verify_request(
        self,
        root_fd: int,
        record: dict[str, Any],
        request: dict[str, Any],
        suffix: str,
    ) -> None:
        self._verify_file(root_fd, record, suffix)
        self._verify_with_unpack(root_fd, record, request, suffix)
        self._verify_file(root_fd, record, suffix)

    def _create_ready(self, root_fd: int, record: dict[str, Any]) -> None:
        try:
            self._create_file(
                root_fd,
                self._entry_name(record["operation_id"], ".ready"),
                self._readiness(record),
                "ready marker",
            )
        except BaseException:
            try:
                self._create_file(
                    root_fd,
                    self._entry_name(record["operation_id"], ".uncertain"),
                    _UNCERTAIN_CONTENT,
                    "uncertainty marker",
                )
            except BaseException:
                pass
            raise

    def _admission(
        self,
        admissions: DeploymentAdmissionStore,
        operation_id: str,
        generation: int,
        request: dict[str, Any],
        *,
        application: str,
        owner: str,
        bindings_sha256: str,
        artifact_sha256: str,
        allow_completed: bool,
    ) -> dict[str, Any]:
        status = admissions.status(operation_id, owner=owner)
        if status["operation_id"] != operation_id or status["owner"] != owner:
            raise ValueError("Target artifact admission identity does not match")
        if status["application"] != application:
            raise ValueError("Target artifact application does not match its admission")
        if status["generation"] != generation:
            raise ValueError("Target artifact generation does not match its admission")
        if (status["request_id"] != request["request_id"]
                or status["project"] != request["project"]
                or status["request_sha256"] != request_digest(request)
                or status["source"] != request["source"]):
            raise ValueError("Build request does not match the target artifact admission")
        if status["bindings_sha256"] != bindings_sha256:
            raise ValueError("Target bindings do not match the artifact admission")
        state = status["state"]
        if state == "reserved":
            if (status["effective_status"] != "reserved" or status["expired"]
                    or status["superseded"] or status["artifact_sha256"] is not None):
                raise ValueError("Target artifact admission is expired or superseded")
            return status
        if (allow_completed and state == "completed"
                and status["artifact_sha256"] == artifact_sha256):
            return status
        if state == "cancelled":
            raise ValueError("Target artifact admission is cancelled")
        if state == "completed":
            raise ValueError("Completed admission is bound to a different artifact")
        if state in {"activating", "uncertain"}:
            raise RuntimeError("Target artifact admission activation is uncertain")
        raise ValueError("Target artifact admission is not current and reserved")

    @staticmethod
    def _intent_matches(expected: dict[str, Any], retained: dict[str, Any]) -> None:
        if retained["owner"] != expected["owner"]:
            raise PermissionError("Target artifact operation belongs to another principal")
        if retained != expected:
            raise ValueError("Target artifact operation is already bound to different inputs")

    @staticmethod
    def _receipt(record: dict[str, Any]) -> dict[str, Any]:
        return {
            "operation_id": record["operation_id"],
            "application": record["application"],
            "generation": record["generation"],
            "request_id": record["request_id"],
            "request_sha256": record["request_sha256"],
            "source_sha256": record["source"]["snapshot_sha256"],
            "bindings_sha256": record["bindings_sha256"],
            "artifact_sha256": record["artifact_sha256"],
            "artifact_size": record["artifact_size"],
        }

    def stage(
        self,
        operation_id: str,
        generation: int,
        request: object,
        *,
        application: str,
        owner: str,
        bindings_sha256: str,
        artifact_sha256: str,
        artifact_size: int,
        source: BinaryIO | None,
        admissions: DeploymentAdmissionStore,
    ) -> dict[str, Any]:
        """Durably bind one reserved admission to one verified bundle.

        A new or interrupted upload needs the entire stream. Replays may omit
        it only for a complete ready bundle. Supplied streams are consumed and
        verified. Admission checks occur outside the staging lock so an
        activation callback can safely acquire this store while holding the
        admission lock.
        """
        operation_id = hexadecimal(operation_id, "Operation ID")
        if type(generation) is not int or not 1 <= generation <= 2**63 - 1:
            raise ValueError("Generation is outside supported limits")
        app = _application(application)
        principal = build_owner(owner)
        bindings = hexadecimal(bindings_sha256, "Bindings digest", SHA256_PATTERN)
        artifact = hexadecimal(artifact_sha256, "Artifact digest", SHA256_PATTERN)
        job = parse_build_request(request)
        if operation_id == job["request_id"]:
            raise ValueError("Admission operation ID must differ from the build request ID")
        size = bounded_integer(artifact_size, 1, 2**63 - 1, "Artifact size")
        expanded_limit = job["limits"]["artifact_bytes"]
        if size > len(MAGIC) + 8 + MAX_DESCRIPTOR_BYTES + expanded_limit:
            raise ValueError("Artifact wire size exceeds the request bounds")
        if source is not None and not callable(getattr(source, "read", None)):
            raise ValueError("Target artifact source must be a binary stream")
        if not isinstance(admissions, DeploymentAdmissionStore):
            raise ValueError("Target artifact staging requires a deployment admission store")

        reservation = self._reservation(size, expanded_limit)
        if reservation > 2**63 - 1:
            raise ValueError("Target artifact reservation exceeds supported bounds")
        expected = {
            "schema": 1,
            "operation_id": operation_id,
            "owner": principal,
            "application": app,
            "generation": generation,
            "request_id": job["request_id"],
            "request_sha256": request_digest(job),
            "source": job["source"],
            "bindings_sha256": bindings,
            "artifact_sha256": artifact,
            "artifact_size": size,
            "expanded_limit": expanded_limit,
            "reservation_bytes": reservation,
        }

        # This first check happens before the store lock or any stream read.
        initial_status = self._admission(
            admissions, operation_id, generation, job, application=app, owner=principal,
            bindings_sha256=bindings, artifact_sha256=artifact, allow_completed=True,
        )
        created = False
        resume = False
        with self._locked() as root_fd:
            records, reserved, metadata_bytes = self._scan(root_fd)
            retained = records.get(operation_id)
            if retained is not None:
                record, _encoded_size, suffixes = retained
                self._intent_matches(expected, record)
                if ".uncertain" in suffixes:
                    raise RuntimeError("Target artifact staging is uncertain and requires reconciliation")
                if ".ready" in suffixes and ".bundle" in suffixes:
                    self._verify_request(root_fd, record, job, ".bundle")
                    if source is not None:
                        self._consume_replay(source, record)
                elif (initial_status["state"] != "reserved" or source is None
                      or suffixes - {".intent.json", ".part"}):
                    raise ValueError("Incomplete or ambiguous target artifact evidence is retained")
                else:
                    created = True
                    resume = ".part" in suffixes
            else:
                if initial_status["state"] != "reserved":
                    raise ValueError("A completed admission cannot start fresh artifact staging")
                if source is None:
                    raise ValueError("A new target artifact stage requires a binary stream")
                if len(records) >= MAX_RECORDS:
                    raise TargetArtifactCapacityError(
                        "artifact_record_limit", "Target artifact replay history is full; retained evidence cannot be pruned",
                    )
                if sum(".retired" not in suffixes for _, _, suffixes in records.values()) >= self.max_records:
                    raise TargetArtifactCapacityError(
                        "artifact_record_limit", "Target artifact payload record capacity is full",
                    )
                if reserved + reservation > self.max_bytes:
                    raise TargetArtifactCapacityError(
                        "artifact_byte_limit", "Target artifact store lacks capacity for the full reservation",
                    )
                if metadata_bytes + MAX_INTENT_BYTES > MAX_RETAINED_METADATA_BYTES:
                    raise TargetArtifactCapacityError(
                        "artifact_record_limit", "Target artifact store lacks retained metadata capacity",
                    )
                created = True

            if created:
                assert source is not None
                try:
                    if retained is None:
                        self._create_intent(root_fd, expected)
                    self._write_part(root_fd, expected, source, resume=resume)
                    self._verify_request(root_fd, expected, job, ".part")
                except Exception as error:
                    if storage_exhausted(error):
                        self._withdraw(root_fd, operation_id)
                    raise

        # Recheck the reservation after consuming and verifying the complete body.
        self._admission(
            admissions, operation_id, generation, job, application=app, owner=principal,
            bindings_sha256=bindings, artifact_sha256=artifact,
            allow_completed=not created,
        )

        if created:
            # The stream and archive are verified, and admission status was read
            # without the staging lock. Reacquire the stable lock before publish.
            with self._locked() as root_fd:
                records, _reserved, _metadata_bytes = self._scan(root_fd)
                retained = records.get(operation_id)
                if retained is None:
                    raise ValueError("Target artifact intent disappeared before publication")
                record, _encoded_size, suffixes = retained
                self._intent_matches(expected, record)
                if ".uncertain" in suffixes:
                    raise RuntimeError("Target artifact staging is uncertain and requires reconciliation")
                if suffixes != {".intent.json", ".part"}:
                    raise ValueError("Target artifact evidence changed before publication")
                self._verify_file(root_fd, record, ".part")
                try:
                    rename_noreplace(
                        root_fd, self._entry_name(operation_id, ".part"),
                        self._entry_name(operation_id, ".bundle"),
                    )
                    # Failure here is uncertain: keep the published evidence but do
                    # not create the ready marker that permits replay acknowledgement.
                    self._sync_after_rename(root_fd)
                    self._verify_file(root_fd, record, ".bundle")
                    self._create_ready(root_fd, record)
                except Exception as error:
                    if storage_exhausted(error):
                        self._withdraw(root_fd, operation_id)
                    raise

        # Final status check occurs outside the staging lock, including replays.
        self._admission(
            admissions, operation_id, generation, job, application=app, owner=principal,
            bindings_sha256=bindings, artifact_sha256=artifact, allow_completed=not created,
        )
        return self._receipt(expected)

    @contextmanager
    def open_verified_bundle(
        self,
        operation_id: str,
        generation: int,
        request: object,
        *,
        application: str,
        owner: str,
        bindings_sha256: str,
        artifact_sha256: str,
    ) -> Iterator[str]:
        """Yield the protected bundle path for a trusted activation callback.

        The caller must already hold the admission activation lock and have
        checked current owner, application policy, generation, expiry,
        cancellation, request identity, and bindings. This accessor deliberately
        does not call ``admissions.status()``. It derives size and reservation
        from the validated matching intent, accepts no path from the caller,
        and holds the staging lock and a read-only file descriptor while yielding
        the protected path.
        """
        operation_id = hexadecimal(operation_id, "Operation ID")
        if type(generation) is not int or not 1 <= generation <= 2**63 - 1:
            raise ValueError("Generation is outside supported limits")
        app = _application(application)
        principal = build_owner(owner)
        bindings = hexadecimal(bindings_sha256, "Bindings digest", SHA256_PATTERN)
        artifact = hexadecimal(artifact_sha256, "Artifact digest", SHA256_PATTERN)
        job = parse_build_request(request)
        expected = {
            "schema": 1,
            "operation_id": operation_id,
            "owner": principal,
            "application": app,
            "generation": generation,
            "request_id": job["request_id"],
            "request_sha256": request_digest(job),
            "source": job["source"],
            "bindings_sha256": bindings,
            "artifact_sha256": artifact,
            "expanded_limit": job["limits"]["artifact_bytes"],
        }
        if operation_id == job["request_id"]:
            raise ValueError("Admission operation ID must differ from the build request ID")

        with self._locked() as root_fd:
            records, _reserved, _metadata_bytes = self._scan(root_fd)
            retained = records.get(operation_id)
            if retained is None:
                raise ValueError("Verified target artifact was not found")
            record, _encoded_size, suffixes = retained
            size = record["artifact_size"]
            expected["artifact_size"] = size
            expected["reservation_bytes"] = self._reservation(
                size, job["limits"]["artifact_bytes"],
            )
            self._intent_matches(expected, record)
            if ".uncertain" in suffixes:
                raise RuntimeError("Target artifact staging is uncertain and requires reconciliation")
            if ".ready" not in suffixes or ".bundle" not in suffixes:
                raise ValueError("Target artifact is not durably published")
            marker = self._read_fixed(
                root_fd, self._entry_name(operation_id, ".ready"), "ready marker",
                modes=frozenset({0o400, 0o600}),
            )
            if marker != self._readiness(record):
                raise ValueError("Target artifact ready marker does not match its intent")
            identity = self._verify_file(root_fd, record, ".bundle")
            name = self._entry_name(operation_id, ".bundle")
            bundle_path = os.path.join(self.root, name)
            descriptor = os.open(name, _READ, dir_fd=root_fd)
            try:
                opened = os.fstat(descriptor)
                _check_regular(opened, "published bundle", modes=frozenset({0o400}), exact_size=size)
                named = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
                if _identity(opened) != identity or _identity(named) != identity:
                    raise ValueError("Target artifact bundle changed before activation")
                os.lseek(descriptor, 0, os.SEEK_SET)
                stream = os.fdopen(descriptor, "rb")
                descriptor = -1
                with stream:
                    yield bundle_path
                    opened_after = os.fstat(stream.fileno())
                    named_after = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
                    _check_regular(
                        opened_after, "published bundle", modes=frozenset({0o400}),
                        exact_size=size,
                    )
                    _check_regular(
                        named_after, "published bundle", modes=frozenset({0o400}),
                        exact_size=size,
                    )
                    if (_identity(opened_after) != identity
                            or _identity(named_after) != identity):
                        raise ValueError("Target artifact bundle changed during activation")
            finally:
                if descriptor >= 0:
                    os.close(descriptor)
