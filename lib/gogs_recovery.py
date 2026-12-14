"""Compare published Git refs and prove recovery from a fresh Gogs checkout."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from lib.gogs_repository import (
    gogs_origin,
    normalize_repository_url,
    trusted_ca_path,
    validate_mirror_remote,
)
from lib.types import JSONDict
from lib.validation import validate_filesystem_path, validate_git_ref_name


def check_git_environment() -> None:
    """Keep Git writes, certificate checks and the recovery cache in scope."""
    for key in (
        "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
        "GIT_CONFIG", "GIT_SSL_NO_VERIFY", "GIT_SSL_CAINFO", "GIT_SSL_CAPATH",
        "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    ):
        if os.environ.get(key):
            raise ValueError(f"Unset {key} before running Gogs repository operations")


def run_git(
    root: Path, *args: str, operation: str, timeout: int = 120,
    optional: bool = False,
) -> str:
    """Run non-interactively. Git and helper diagnostics can contain credentials."""
    result = subprocess.run(
        ["git", "-C", str(root), "-c", "http.sslVerify=true",
         "-c", "http.followRedirects=false", *args],
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_LFS_SKIP_SMUDGE": "1"},
        stdin=subprocess.DEVNULL, text=True, capture_output=True,
        check=False, timeout=timeout,
    )
    if optional and result.returncode == 1:
        return ""
    if result.returncode:
        raise RuntimeError(f"{operation} failed (Git exit {result.returncode})")
    return result.stdout


def _url_setting(root: Path, url: str, key: str) -> str:
    return run_git(
        root, "config", "--get-urlmatch", key, url,
        operation="Reading Git HTTPS settings", optional=True,
    ).removesuffix("\n")


def remote_url(root: Path, remote: str, *, push: bool = False) -> str:
    """Reject ambiguous destinations, including Git URL rewrites."""
    source = remote == "origin"
    key = "pushurl" if push else "url"
    raw = run_git(
        root, "config", "--get-all", f"remote.{remote}.{key}",
        operation="Reading configured remote",
    ).splitlines()
    args = ["remote", "get-url", "--all"]
    if push:
        args.append("--push")
    resolved = run_git(root, *args, remote, operation="Resolving remote").splitlines()
    if len(set(raw)) != 1 or raw != resolved or (push and len(raw) != 1):
        raise ValueError("Expected one remote destination without Git URL rewrites")
    url = normalize_repository_url(raw[0], label="Remote URL", github=source)
    if not source:
        gogs_origin(url)
    verify = _url_setting(root, url, "http.sslVerify")
    if verify.lower() not in {"1", "true", "yes", "on"}:
        raise ValueError("HTTPS certificate verification must be enabled")
    return url


@dataclass(frozen=True)
class PublishedRefs:
    default: str | None
    refs: dict[str, str]


def published_refs(root: Path, remote: str) -> PublishedRefs:
    output = run_git(
        root, "ls-remote", "--symref", remote, "HEAD", "refs/heads/*", "refs/tags/*",
        operation=f"Reading published refs on {remote}",
    )
    default = None
    refs = {}
    for line in output.splitlines():
        value, sep, name = line.partition("\t")
        if name == "HEAD" and value.startswith("ref: refs/heads/"):
            default = validate_git_ref_name(value.removeprefix("ref: refs/heads/"))
        elif name == "HEAD" or name.endswith("^{}"):
            continue
        elif (
            not sep or not name.startswith(("refs/heads/", "refs/tags/"))
            or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value)
            or name in refs
        ):
            raise RuntimeError("Unexpected Git ref advertisement")
        else:
            validate_git_ref_name(name.split("/", 2)[2])
            refs[name] = value
    return PublishedRefs(default, refs)


def seed_repository(root: Path, mirror: str, url: str, branch: str | None) -> int:
    """Copy only missing published names, with a create-only lease on each ref."""
    remote_url(root, "origin")
    if remote_url(root, mirror) != url or remote_url(root, mirror, push=True) != url:
        raise ValueError("Gogs fetch and push destinations must match the private repository")
    if os.environ.get("GIT_LFS_SKIP_PUSH"):
        raise ValueError("Unset GIT_LFS_SKIP_PUSH before seeding Gogs")
    source = published_refs(root, "origin")
    target = published_refs(root, mirror)
    if not source.refs or (branch and f"refs/heads/{branch}" not in source.refs):
        raise RuntimeError("Publish the intended branch on GitHub before seeding")
    if any(source.refs.get(name) != oid for name, oid in target.refs.items()):
        raise RuntimeError("Gogs has different refs. Reconcile them before seeding")
    missing = {name: oid for name, oid in source.refs.items() if name not in target.refs}
    if not missing:
        return 0
    # The source is the advertised GitHub snapshot, never local branches or tags.
    run_git(
        root, "fetch", "--no-tags", "--no-prune", "--no-write-fetch-head",
        "--no-recurse-submodules", "--refmap=",
        "origin", *missing, operation="Fetching published GitHub objects", timeout=900,
    )
    settings = [
        "-c", f"remote.{mirror}.mirror=false", "-c", "lfs.allowincompletepush=false",
        "-c", f"lfs.pushurl={url}/info/lfs", "-c", "lfs.remote.autodetect=false",
    ]
    run_git(
        root, *settings, "lfs", "push", "--all", mirror, *dict.fromkeys(missing.values()),
        operation="Uploading published LFS history to Gogs", timeout=3600,
    )
    run_git(
        root, *settings, "push", "--atomic", "--no-follow-tags", "--recurse-submodules=no",
        *(f"--force-with-lease={name}:" for name in missing),
        mirror, *(f"{oid}:{name}" for name, oid in missing.items()),
        operation="Creating missing Gogs refs", timeout=1800,
    )
    if published_refs(root, mirror).refs != source.refs:
        raise RuntimeError("Gogs refs differ from the seeded GitHub snapshot")
    return len(missing)


def _recovery_settings(root: Path, url: str, storage: Path) -> list[str]:
    """Carry over trusted HTTPS settings, never copy the source Git config."""
    origin = gogs_origin(url)
    settings = [
        "core.hooksPath=/dev/null", f"http.{origin}/.sslVerify=true",
        f"lfs.storage={storage}", f"lfs.url={url}/info/lfs",
        "lfs.remote.autodetect=false", "lfs.remote.searchall=false",
        "lfs.fetchinclude=", "lfs.fetchexclude=", "lfs.skipdownloaderrors=false",
    ]
    ca = _url_setting(root, url, "http.sslCAInfo")
    if ca:
        settings.append(f"http.{origin}/.sslCAInfo={trusted_ca_path(str(root), ca)}")
    if _url_setting(root, url, "credential.helper") == "libsecret":
        settings.extend([
            f"credential.{origin}.helper=", f"credential.{origin}.helper=libsecret",
            f"credential.{origin}.useHttpPath=false",
        ])
    username = _url_setting(root, url, "credential.username")
    if username:
        if not re.fullmatch(r"[A-Za-z0-9._-]+", username):
            raise ValueError("Unexpected Gogs credential username")
        settings.append(f"credential.{origin}.username={username}")
    return [item for setting in settings for item in ("-c", setting)]


def _check_assets(clone: Path, listing: str) -> JSONDict:
    try:
        files = json.loads(listing)["files"]
    except (TypeError, KeyError, ValueError) as exc:
        raise RuntimeError("Git LFS did not return an asset inventory") from exc
    # git-lfs serializes an empty slice as null on some versions.
    if files is None:
        files = []
    if not isinstance(files, list):
        raise RuntimeError("Invalid Git LFS asset inventory")
    objects: dict[str, int] = {}
    for entry in files:
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            raise RuntimeError("Invalid Git LFS asset entry")
        path = clone / entry["name"]
        if (
            not path.is_relative_to(clone) or path.resolve() != path
            or not path.is_file() or entry.get("oid_type") != "sha256"
            or path.stat().st_size != entry.get("size")
        ):
            raise RuntimeError("An LFS asset is missing, unsafe or the wrong size")
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != entry.get("oid"):
            raise RuntimeError("A restored asset failed its LFS SHA-256 check")
        objects[digest] = entry["size"]
    return {"paths": len(files), "objects": len(objects), "bytes": sum(objects.values())}


def recover_assets(root: Path, url: str, revision: str) -> JSONDict:
    with tempfile.TemporaryDirectory(prefix="basaltwater-gogs-") as directory:
        temp = Path(directory).resolve()
        clone = temp / "recovery"
        settings = _recovery_settings(root, url, temp / "lfs")
        effective = run_git(
            temp, *settings, "ls-remote", "--get-url", url, operation="Checking clone URL",
        )
        if effective.strip() != url:
            raise ValueError("Remove the Git URL rewrite before verifying Gogs")
        run_git(
            temp, *settings, "clone", "--no-checkout", "--single-branch", "--depth=1",
            "--", url, str(clone), operation="Cloning the Gogs default branch", timeout=900,
        )
        head = run_git(clone, *settings, "rev-parse", "HEAD", operation="Reading clone HEAD")
        if head.strip() != revision:
            raise RuntimeError("The Gogs clone differs from the advertised default branch")
        # Without filters, lfs pull can download successfully but leave pointers.
        run_git(clone, *settings, "lfs", "install", "--local", "--skip-repo",
                operation="Installing temporary LFS filters")
        run_git(clone, *settings, "checkout", "--detach", revision,
                operation="Checking out Gogs pointers", timeout=900)
        run_git(clone, *settings, "lfs", "pull", "--include=", "--exclude=", "origin",
                operation="Downloading the Gogs LFS assets", timeout=3600)
        run_git(clone, *settings, "lfs", "fsck", "--dry-run", "--objects", "--pointers",
                "HEAD", operation="Checking Git LFS pointers and objects", timeout=900)
        listing = run_git(clone, *settings, "lfs", "ls-files", "--json", "HEAD",
                          operation="Listing restored assets")
        return _check_assets(clone, listing)


def verify_repository(
    repository: str, mirror_remote: str = "gogs", default_branch: str | None = None,
) -> JSONDict:
    check_git_environment()
    validate_mirror_remote(mirror_remote)
    root = Path(repository).expanduser().resolve()
    validate_filesystem_path(str(root), must_exist=True)
    remote_url(root, "origin")
    url = remote_url(root, mirror_remote)
    source = published_refs(root, "origin")
    mirror = published_refs(root, mirror_remote)
    if source.refs != mirror.refs:
        raise RuntimeError("Published GitHub and Gogs branches or tags differ")
    branch = default_branch or source.default
    key = f"refs/heads/{branch}"
    if not branch or mirror.default != branch or key not in source.refs:
        raise RuntimeError("Gogs HEAD does not select the expected published branch")
    return {
        "branch": branch, "revision": source.refs[key],
        "branches": sum(name.startswith("refs/heads/") for name in source.refs),
        "tags": sum(name.startswith("refs/tags/") for name in source.refs),
        "lfs": recover_assets(root, url, source.refs[key]),
    }
