"""Broker-owned build output snapshots and verified, bounded release bundles.

The caller must stop build processes before packaging and keep its private
artifact parent inaccessible to the build identity. No project archive is
trusted. Files are hashed while copied through no-follow descriptors into
private storage; bundle emission reads only that snapshot.
Authentication and platform/runtime authorization belong to the caller.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import shutil
import stat
from contextlib import contextmanager
from typing import Any, BinaryIO, Iterator

from lib.atomic_io import rename_noreplace
from lib.builds.protocol import (
    CONTROL_NAMES,
    MAX_DESCRIPTOR_BYTES,
    decode_document,
    encode_document,
    parse_artifact_descriptor,
    parse_build_request,
    request_digest,
    validate_artifact_for_request,
    validate_artifact_path,
)
from lib.validation import validate_filesystem_path


MAGIC = b"BASALTWATER-ARTIFACT\x00\x01\n"
_CHUNK = 1024 * 1024
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


@contextmanager
def _directory(path: str) -> Iterator[int]:
    """Open every path component without following symbolic links."""
    validate_filesystem_path(path)
    descriptor = os.open("/", _DIRECTORY)
    try:
        for part in os.path.abspath(path).split("/")[1:]:
            if part:
                child = os.open(part, _DIRECTORY, dir_fd=descriptor)
                os.close(descriptor)
                descriptor = child
        yield descriptor
    finally:
        os.close(descriptor)


@contextmanager
def _parent(path: str) -> Iterator[tuple[int, str]]:
    """Require a private broker/controller-owned publication directory."""
    validate_filesystem_path(path)
    absolute = os.path.abspath(path)
    parent, name = os.path.split(absolute)
    if not name:
        raise ValueError("Artifact destination must name a new entry")
    with _directory(parent) as descriptor:
        info = os.fstat(descriptor)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise ValueError("Artifact parent must be private and owned by the broker")
        try:
            os.stat(name, dir_fd=descriptor, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise FileExistsError("Artifact destination already exists")
        yield descriptor, name


@contextmanager
def _temporary_tree(parent: int) -> Iterator[tuple[str, int]]:
    name = ".artifact-" + secrets.token_hex(16)
    os.mkdir(name, mode=0o700, dir_fd=parent)
    descriptor = os.open(name, _DIRECTORY, dir_fd=parent)
    try:
        yield name, descriptor
    finally:
        os.close(descriptor)
        try:
            shutil.rmtree(name, dir_fd=parent)
        except FileNotFoundError:
            pass


@contextmanager
def _relative_parent(root: int, path: str, *, create: bool = False) -> Iterator[tuple[int, str]]:
    validate_artifact_path(path)
    parts = path.split("/")
    descriptor = os.dup(root)
    try:
        for part in parts[:-1]:
            if create:
                try:
                    os.mkdir(part, mode=0o755, dir_fd=descriptor)
                except FileExistsError:
                    pass
            child = os.open(part, _DIRECTORY, dir_fd=descriptor)
            if create:
                os.fchmod(child, 0o755)
            os.close(descriptor)
            descriptor = child
        yield descriptor, parts[-1]
    finally:
        os.close(descriptor)


@contextmanager
def _regular(root: int, path: str) -> Iterator[BinaryIO]:
    with _relative_parent(root, path) as (parent, name):
        descriptor = os.open(name, _READ, dir_fd=parent)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("Artifact entry must be a regular file")
        stream = os.fdopen(descriptor, "rb")
    except BaseException:
        os.close(descriptor)
        raise
    with stream:
        yield stream


def _copy_file(source: int, destination: int, name: str, budget: dict[str, int]) -> dict[str, Any]:
    descriptor = os.open(name, _READ, dir_fd=source)
    with os.fdopen(descriptor, "rb") as incoming:
        before = os.fstat(incoming.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise ValueError("Build exports must be regular files without hard links")
        if before.st_size > budget["bytes"]:
            raise ValueError("Build exports exceed the admitted byte limit")
        output = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=destination)
        with os.fdopen(output, "wb") as outgoing:
            digest = hashlib.sha256()
            remaining = before.st_size
            while remaining:
                content = incoming.read(min(_CHUNK, remaining))
                if not content:
                    raise ValueError("Build export changed during snapshot")
                outgoing.write(content)
                digest.update(content)
                remaining -= len(content)
            if incoming.read(1):
                raise ValueError("Build export grew during snapshot")
            after = os.fstat(incoming.fileno())
            if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                    after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                raise ValueError("Build export changed during snapshot")
            os.fchmod(outgoing.fileno(), 0o755 if before.st_mode & 0o111 else 0o644)
        budget["bytes"] -= before.st_size
        return {"kind": "file", "size": before.st_size,
                "sha256": digest.hexdigest(), "executable": bool(before.st_mode & 0o111)}


def _snapshot(source: int, destination: int, exports: list[str], limits: dict) -> list[dict[str, Any]]:
    """Copy selected outputs into private storage; never traverse a job link."""
    entries: dict[str, dict[str, Any]] = {}
    budget = {"bytes": limits["artifact_bytes"]}

    def copy(parent: int, target: int, name: str, path: str, *, recurse: bool) -> None:
        validate_artifact_path(path)
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        directory = stat.S_ISDIR(info.st_mode)
        if not directory and not stat.S_ISREG(info.st_mode):
            raise ValueError("Build export contains a link or special file")
        if path not in entries:
            if len(entries) >= limits["artifact_entries"]:
                raise ValueError("Build exports exceed the admitted entry limit")
            if directory:
                os.mkdir(name, mode=0o755, dir_fd=target)
                entry = {"kind": "directory", "size": 0, "sha256": "", "executable": False}
            else:
                entry = _copy_file(parent, target, name, budget)
            entries[path] = {"path": path, **entry}
        if directory and recurse:
            child = os.open(name, _DIRECTORY, dir_fd=parent)
            output = os.open(name, _DIRECTORY, dir_fd=target)
            try:
                with os.scandir(child) as children:
                    for entry in children:
                        if entry.name.casefold() not in CONTROL_NAMES:
                            copy(child, output, entry.name, path + "/" + entry.name, recurse=True)
            finally:
                os.close(output)
                os.close(child)

    for export in exports:
        if export == ".":
            with os.scandir(source) as children:
                for entry in children:
                    if entry.name.casefold() not in CONTROL_NAMES:
                        copy(source, destination, entry.name, entry.name, recurse=True)
            continue
        parts = export.split("/")
        parent, target = os.dup(source), os.dup(destination)
        try:
            for index, name in enumerate(parts):
                path = "/".join(parts[:index + 1])
                copy(parent, target, name, path, recurse=index == len(parts) - 1)
                if index != len(parts) - 1:
                    child = os.open(name, _DIRECTORY, dir_fd=parent)
                    os.close(parent)
                    parent = child
                    child = os.open(name, _DIRECTORY, dir_fd=target)
                    os.close(target)
                    target = child
        finally:
            os.close(parent)
            os.close(target)
    return [entries[path] for path in sorted(entries)]


def create_artifact(workspace: str, request: object, destination: str, *,
                    toolchains: dict[str, str] | None = None) -> dict[str, Any]:
    """Publish a new bundle from stopped build output, without replacing a file.

    The result describes the bundle digest, byte count and verified descriptor.
    A failure after publication may leave the complete file; callers reconcile
    their durable operation rather than blindly replacing it on retry.
    """
    job = parse_build_request(request)
    with _parent(destination) as (parent, name), _temporary_tree(parent) as (_, snapshot):
        with _directory(workspace) as source:
            entries = _snapshot(source, snapshot,
                                [path for item in job["components"] for path in item["artifacts"]],
                                job["limits"])
        descriptor = validate_artifact_for_request({
            "schema": 1, "request_id": job["request_id"], "project": job["project"],
            "request_sha256": request_digest(job), "source": job["source"],
            "platform": job["platform"], "components": [
                {key: item[key] for key in ("name", "type", "artifacts")}
                for item in job["components"]],
            "toolchains": toolchains or {}, "entries": entries,
        }, job)

        def files() -> Iterator[bytes]:
            for entry in descriptor["entries"]:
                if entry["kind"] == "file":
                    with _regular(snapshot, entry["path"]) as incoming:
                        while content := incoming.read(_CHUNK):
                            yield content

        return _write_bundle(parent, name, descriptor, files())


def _write_bundle(parent: int, name: str, descriptor: dict[str, Any],
                  payload: Iterator[bytes]) -> dict[str, Any]:
    """Publish one complete bundle; an error while reading ``payload`` publishes nothing."""
    encoded = encode_document(descriptor, maximum=MAX_DESCRIPTOR_BYTES)
    temporary = ".bundle-" + secrets.token_hex(16)
    descriptor_fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                            0o600, dir_fd=parent)
    digest, size = hashlib.sha256(), 0
    try:
        with os.fdopen(descriptor_fd, "wb") as stream:
            def write(content: bytes) -> None:
                nonlocal size
                stream.write(content)
                digest.update(content)
                size += len(content)
            write(MAGIC + len(encoded).to_bytes(8, "big") + encoded)
            for content in payload:
                write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
        os.fsync(parent)
    finally:
        os.unlink(temporary, dir_fd=parent)
    return {"sha256": digest.hexdigest(), "size": size, "descriptor": descriptor}


def readdress_artifact(bundle: str, request: object, destination: str, *,
                       expected_sha256: str) -> dict[str, Any]:
    """Copy a finished bundle for another request with the same build inputs.

    Only the descriptor's request identity changes. The new request must name
    the same commit, manifest, platform and exports, and the whole original
    bundle must match ``expected_sha256`` before the copy is published. Callers
    decide whether the builds are equivalent and still unpack the result.
    """
    job = parse_build_request(request)
    with _parent(destination) as (parent, name):
        bundle_parent, bundle_name = os.path.split(os.path.abspath(bundle))
        with _directory(bundle_parent) as incoming_parent, _regular(incoming_parent, bundle_name) as stream:
            original = hashlib.sha256()

            def read(size: int) -> bytes:
                content = stream.read(size)
                if len(content) != size:
                    raise ValueError("Truncated artifact bundle")
                original.update(content)
                return content

            if read(len(MAGIC)) != MAGIC:
                raise ValueError("Unsupported artifact bundle format")
            length = int.from_bytes(read(8), "big")
            if not 1 <= length <= MAX_DESCRIPTOR_BYTES:
                raise ValueError("Artifact descriptor exceeds its byte limit")
            built = parse_artifact_descriptor(decode_document(read(length), maximum=MAX_DESCRIPTOR_BYTES))
            if any(built["source"][key] != job["source"][key] for key in ("revision", "manifest_sha256")):
                raise ValueError("Artifact was built from a different commit")
            descriptor = validate_artifact_for_request({
                **built, "request_id": job["request_id"], "project": job["project"],
                "request_sha256": request_digest(job), "source": job["source"],
            }, job)

            def payload() -> Iterator[bytes]:
                remaining = sum(entry["size"] for entry in descriptor["entries"])
                while remaining:
                    content = read(min(remaining, _CHUNK))
                    yield content
                    remaining -= len(content)
                if stream.read(1):
                    raise ValueError("Unexpected bytes after artifact inventory")
                if original.hexdigest() != expected_sha256:
                    raise ValueError("Artifact bundle checksum mismatch")

            return _write_bundle(parent, name, descriptor, payload())


def unpack_artifact(bundle: str, request: object, destination: str, *,
                    expected_sha256: str) -> dict[str, Any]:
    """Verify every byte into a new private tree before publishing that tree."""
    if (not isinstance(expected_sha256, str) or len(expected_sha256) != 64
            or any(char not in "0123456789abcdef" for char in expected_sha256)):
        raise ValueError("An expected artifact digest is required")
    job = parse_build_request(request)
    with _parent(destination) as (parent, name), _temporary_tree(parent) as (temporary, root):
        bundle_parent, bundle_name = os.path.split(os.path.abspath(bundle))
        with _directory(bundle_parent) as incoming_parent, _regular(incoming_parent, bundle_name) as stream:
            digest = hashlib.sha256()

            def read(size):
                content = stream.read(size)
                digest.update(content)
                if len(content) != size:
                    raise ValueError("Truncated artifact bundle")
                return content

            if read(len(MAGIC)) != MAGIC:
                raise ValueError("Unsupported artifact bundle format")
            length = int.from_bytes(read(8), "big")
            if not 1 <= length <= MAX_DESCRIPTOR_BYTES:
                raise ValueError("Artifact descriptor exceeds its byte limit")
            descriptor = validate_artifact_for_request(
                decode_document(read(length), maximum=MAX_DESCRIPTOR_BYTES), job)
            for entry in descriptor["entries"]:
                with _relative_parent(root, entry["path"], create=True) as (directory, leaf):
                    if entry["kind"] == "directory":
                        try:
                            os.mkdir(leaf, mode=0o755, dir_fd=directory)
                        except FileExistsError:
                            pass
                        child = os.open(leaf, _DIRECTORY, dir_fd=directory)
                        try:
                            os.fchmod(child, 0o755)
                        finally:
                            os.close(child)
                        continue
                    output = os.open(leaf, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                     0o600, dir_fd=directory)
                    file_digest, remaining = hashlib.sha256(), entry["size"]
                    with os.fdopen(output, "wb") as outgoing:
                        while remaining:
                            content = read(min(_CHUNK, remaining))
                            outgoing.write(content)
                            file_digest.update(content)
                            remaining -= len(content)
                        if file_digest.hexdigest() != entry["sha256"]:
                            raise ValueError("Artifact file checksum mismatch")
                        os.fchmod(outgoing.fileno(), 0o755 if entry["executable"] else 0o644)
                        outgoing.flush()
                        os.fsync(outgoing.fileno())
            if stream.read(1):
                raise ValueError("Unexpected bytes after artifact inventory")
            if digest.hexdigest() != expected_sha256:
                raise ValueError("Artifact bundle checksum mismatch")
        # Sync directory entries bottom-up while retaining private root mode.
        for entry in reversed(descriptor["entries"]):
            if entry["kind"] == "directory":
                with _relative_parent(root, entry["path"]) as (directory, leaf):
                    child = os.open(leaf, _DIRECTORY, dir_fd=directory)
                    try:
                        os.fsync(child)
                    finally:
                        os.close(child)
        os.fsync(root)
        rename_noreplace(parent, temporary, name)
        os.fsync(parent)
        return descriptor
