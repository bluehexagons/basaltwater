"""Check and unpack publisher release archives for root-owned tools."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import stat
import tarfile
from typing import Any

from lib.remote_utils import run
from lib.validation import validate_filesystem_path


# Debian 12's Python predates extraction filters, so the checks below must also
# be enough without one.
_EXTRACT_OPTIONS: dict[str, Any] = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}


def require_root_owned(path: Path, *, directory: bool = False, label: str) -> None:
    """Reject links and any component another account could replace."""
    validate_filesystem_path(str(path), must_exist=True)
    for current in (path, *path.parents):
        metadata = current.lstat()
        expected_type = stat.S_ISDIR if current != path or directory else stat.S_ISREG
        if (not expected_type(metadata.st_mode) or metadata.st_uid != 0
                or stat.S_IMODE(metadata.st_mode) & 0o022):
            raise RuntimeError(f"{label} path must be root-owned and not writable by others: {current}")


def download_release_file(url: str, path: Path, *, maximum: int, max_time: int = 180,
                          env: dict[str, str] | None = None) -> None:
    """Fetch one HTTPS file without redirects, stopping a stalled transfer."""
    run(["/usr/bin/curl", "-q", "--fail", "--silent", "--show-error", "--proto", "=https",
         "--connect-timeout", "15", "--speed-limit", "1024", "--speed-time", "60",
         "--max-time", str(max_time), "--max-filesize", str(maximum),
         "--output", str(path), url], env=env, timeout=max_time + 5)


def release_checksum(manifest: Path, filename: str, *, label: str) -> str:
    """Return the one SHA-256 the publisher lists for a file."""
    matches = [parts[0] for line in manifest.read_text(encoding="ascii").splitlines()
               if len(parts := line.split()) == 2 and parts[1] == filename]
    if len(matches) != 1 or not re.fullmatch(r"[0-9a-f]{64}", matches[0]):
        raise RuntimeError(f"Official {label} checksum manifest has no unique SHA-256 for {filename}")
    return matches[0]


def extract_release_archive(archive_path: Path, destination: Path, *, digest: str,
                            member_root: str, label: str) -> Path:
    """Validate bytes and archive paths before making any file available."""
    with archive_path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise RuntimeError(f"{label} archive checksum verification failed")
    with tarfile.open(archive_path, "r:xz") as archive:
        members = archive.getmembers()
        links = {PurePosixPath(member.name) for member in members if member.issym()}
        for member in members:
            path = PurePosixPath(member.name)
            # No member may be written through a link, whatever the link resolves to.
            if (not path.parts or path.parts[0] != member_root or ".." in path.parts
                    or not links.isdisjoint(path.parents)
                    or not (member.isfile() or member.isdir() or member.issym())):
                raise RuntimeError(f"Unsafe {label} archive member: {member.name}")
            if member.issym():
                target = posixpath.normpath(posixpath.join(posixpath.dirname(member.name), member.linkname))
                if target != member_root and not target.startswith(member_root + "/"):
                    raise RuntimeError(f"Escaping {label} archive link: {member.name}")
            member.uid = member.gid = 0
            member.uname = member.gname = ""
            member.mode = 0o755 if member.isdir() or member.mode & stat.S_IXUSR else 0o644
        archive.extractall(destination, **_EXTRACT_OPTIONS)
    root = destination / member_root
    resolved = root.resolve()
    root.chmod(0o755)
    for current, directories, files in os.walk(root, followlinks=False):
        for name in (*directories, *files):
            extracted = Path(current) / name
            if extracted.is_symlink():
                # A chain of links can escape even when each target looks internal.
                if not extracted.resolve().is_relative_to(resolved):
                    raise RuntimeError(f"Escaping {label} archive link: {extracted.relative_to(destination)}")
            elif extracted.is_dir():
                # The filter gives directories the caller's umask, which can be private.
                extracted.chmod(0o755)
    return root
