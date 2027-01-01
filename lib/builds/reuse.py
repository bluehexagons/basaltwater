"""Reuse a finished build for another deployment of the same commit.

A build never learns its destination, so one bundle can serve every target that
needs the same commit, tags, commands, environment, exports, platform, builder
and tool versions. The controller keeps the bundles of successful setups for a
few days and gives a copy its new request identity. The target checks that copy
like any other bundle.

A cached build is never required. An unreadable or changed entry means a build.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import fcntl
import hashlib
import os
import secrets
import time
from typing import Any

from lib.atomic_io import parse_json, write_json_atomic
from lib.builds.client import _open_private_directory, _open_trusted_file
from lib.builds.protocol import MAX_REQUEST_BYTES, encode_document
from lib.builds.setup_retention import (
    BUILD_CACHE, BUILD_CACHE_BYTES, BUILD_CACHE_FREE_BYTES, BUILD_CACHE_PARTIAL, KEPT_SECONDS, prune_locked_build_cache,
)
from lib.builds.values import ID_PATTERN, REUSE_KEY_PATTERN, SHA256_PATTERN, exact_record


_IGNORED_TAGS = "0" * 64
_MAX_RECORD_BYTES = 8192


@dataclass(frozen=True)
class FinishedBuild:
    """A verified bundle and where it was first deployed."""

    path: str
    sha256: str
    size: int
    request_id: str
    site: str
    age_seconds: float | None = None

    def describe(self) -> str:
        """Name the deployment that made this build, with its age once cached."""
        if self.age_seconds is None:
            return self.site
        hours = int(self.age_seconds // 3600)
        age = "less than an hour" if hours < 1 else f"{hours} h" if hours < 48 else f"{hours // 24} days"
        return f"{self.site}, {age} old"


def site_name(deployment: Mapping[str, Any]) -> str:
    """Name a deployment by its first public address."""
    component = deployment["components"][0]
    return component["domain"] + component["path"].rstrip("/")


def reuse_key(request: Mapping[str, Any], *, policy: str, tags_sha256: str | None,
              builder: str | None, tools: Mapping[str, str]) -> str | None:
    """Identify equivalent builds, or return None when each needs its own.

    The digest of the source snapshot is unsuitable: its packed Git history
    differs between clones of one commit. The commit ID already covers the tree
    and history, so only its tags are added. They form the second half, which
    lets a caller explain a build that differs in nothing else.
    """
    if policy == "never" or tags_sha256 is None or builder is None:
        return None
    inputs = {"schema": 1, "builder": builder.lower().rstrip("."), "tools": dict(tools),
              "revision": request["source"]["revision"],
              "manifest_sha256": request["source"]["manifest_sha256"],
              "platform": request["platform"], "components": request["components"]}
    digest = hashlib.sha256(encode_document(inputs, maximum=2 * MAX_REQUEST_BYTES)).hexdigest()
    return digest + "-" + (_IGNORED_TAGS if policy == "ignore-tags" else tags_sha256)


class BuildCache:
    """Private bundles in one controller workspace, each with a small record."""

    def __init__(self, workspace: str) -> None:
        self.root = os.path.join(workspace, BUILD_CACHE)

    def find(self, key: str | None) -> FinishedBuild | None:
        """Return a current entry. Its bytes are checked when it is copied."""
        if key is None or REUSE_KEY_PATTERN.fullmatch(key) is None:
            return None
        path = os.path.join(self.root, key + ".bundle")
        try:
            os.close(_open_private_directory(self.root))
            descriptor, _ = _open_trusted_file(os.path.join(self.root, key + ".json"), "Build record", private=True)
            with os.fdopen(descriptor, "rb") as stream:
                raw = stream.read(_MAX_RECORD_BYTES + 1)
            if len(raw) > _MAX_RECORD_BYTES:
                return None
            record = exact_record(parse_json(raw), {"schema", "sha256", "size", "request_id", "site"}, "cached build")
            descriptor, _ = _open_trusted_file(path, "Cached build", private=True)
            try:
                info = os.fstat(descriptor)
            finally:
                os.close(descriptor)
        except (OSError, ValueError):
            return None
        age = time.time() - info.st_mtime
        if (type(record["schema"]) is not int or record["schema"] != 1 or not 0 <= age < KEPT_SECONDS
                or type(record["size"]) is not int or not 0 < record["size"] == info.st_size <= BUILD_CACHE_BYTES
                or not isinstance(record["sha256"], str) or SHA256_PATTERN.fullmatch(record["sha256"]) is None
                or not isinstance(record["request_id"], str) or ID_PATTERN.fullmatch(record["request_id"]) is None
                or not isinstance(record["site"], str) or not record["site"].isprintable()):
            return None
        return FinishedBuild(path, record["sha256"], record["size"], record["request_id"], record["site"], age)

    def differs_only_in_tags(self, key: str | None) -> bool:
        """Tell whether the cache holds this commit's build from before a tag changed."""
        if key is None or REUSE_KEY_PATTERN.fullmatch(key) is None:
            return False
        inputs = key.split("-")[0]
        try:
            directory = _open_private_directory(self.root)
            try:
                names = os.listdir(directory)
            finally:
                os.close(directory)
        except (OSError, ValueError):
            return False
        return any(name.startswith(inputs + "-") and name.endswith(".json") and name != key + ".json"
                   and self.find(name.removesuffix(".json")) is not None for name in names)

    def discard(self, key: str, *, expected: FinishedBuild | None = None) -> None:
        """Forget a failed entry without removing a concurrent replacement."""
        if REUSE_KEY_PATTERN.fullmatch(key) is None:
            raise ValueError("Invalid build reuse key")
        directory = _open_private_directory(self.root)
        try:
            fcntl.flock(directory, fcntl.LOCK_EX)
            if expected is not None:
                current = self.find(key)
                if current is None or (current.request_id, current.sha256) != (expected.request_id, expected.sha256):
                    return
            for suffix in (".json", ".bundle"):
                try:
                    os.unlink(key + suffix, dir_fd=directory)
                except FileNotFoundError:
                    pass
        finally:
            os.close(directory)

    def keep(self, key: str, build: FinishedBuild) -> bool:
        """Copy a deployed bundle into the cache unless space is short."""
        if REUSE_KEY_PATTERN.fullmatch(key) is None:
            raise ValueError("Invalid build reuse key")
        try:
            os.mkdir(self.root, 0o700)
        except FileExistsError:
            pass
        directory = _open_private_directory(self.root)
        partial = BUILD_CACHE_PARTIAL + secrets.token_hex(16)
        try:
            # Keep the space check and publication under one lock. Different
            # target setups share the workspace and can finish at the same time.
            fcntl.flock(directory, fcntl.LOCK_EX)
            space = os.fstatvfs(directory)
            block = space.f_frsize
            reserve = ((build.size + block - 1) // block + 1) * block
            if reserve > BUILD_CACHE_BYTES:
                return False
            prune_locked_build_cache(directory, apply=True, reserve=reserve)
            space = os.fstatvfs(directory)
            if space.f_bavail * space.f_frsize - reserve < BUILD_CACHE_FREE_BYTES:
                return False
            # Attempts must keep single-link files, so this is a copy.
            source, _ = _open_trusted_file(build.path, "Deployed build", private=True)
            with os.fdopen(source, "rb") as incoming:
                output = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                                 0o600, dir_fd=directory)
                with os.fdopen(output, "wb") as outgoing:
                    remaining = build.size
                    while remaining > 0:
                        data = incoming.read(min(remaining, 1024 * 1024))
                        if not data:
                            raise ValueError("Deployed build was truncated")
                        outgoing.write(data)
                        remaining -= len(data)
                    if incoming.read(1):
                        raise ValueError("Deployed build grew")
                    outgoing.flush()
                    os.fsync(outgoing.fileno())
            os.rename(partial, key + ".bundle", src_dir_fd=directory, dst_dir_fd=directory)
            write_json_atomic(os.path.join(self.root, key + ".json"), {
                "schema": 1, "sha256": build.sha256, "size": build.size,
                "request_id": build.request_id, "site": build.site,
            }, mode=0o600)
            # Account for the actual allocation of the bundle and record.
            prune_locked_build_cache(directory, apply=True)
            return self.find(key) is not None
        finally:
            try:
                os.unlink(partial, dir_fd=directory)
            except FileNotFoundError:
                pass
            finally:
                os.close(directory)


__all__ = ["BuildCache", "FinishedBuild", "reuse_key", "site_name"]
