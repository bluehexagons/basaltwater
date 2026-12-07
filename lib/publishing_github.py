"""Import an exact GitHub release archive without running anything from it."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import http.client
import os
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import time
from urllib.parse import quote, urlsplit
import zipfile
import zlib

from lib.atomic_io import parse_json
from lib.publishing_artifacts import MAX_BYTES, MAX_FILES, relative_path, validate_artifact_name
from lib.publishing_store import safe_text
from lib.release_management import validate_release_sha256_digest, validate_release_tag
from lib.validation import validate_github_token

MAX_ARCHIVE_BYTES = 2 * 1024 ** 3
MAX_METADATA_BYTES = 8 * 1024 ** 2
API_HOST = "api.github.com"
DOWNLOAD_HOSTS = {"release-assets.githubusercontent.com", "objects.githubusercontent.com"}


class ReleaseImportError(ValueError):
    """A fixed diagnostic suitable for the publishing panel."""


def asset_name(value: str) -> str:
    safe_text(value, limit=160)
    if "/" in value or "\\" in value or not value.lower().endswith(".zip"):
        raise ReleaseImportError("Choose the exact name of a .zip release asset.")
    return value


def _github_token(home: Path) -> str:
    from lib.publishing_auth import environment

    env = environment(home)
    gh = shutil.which("gh", path=env["PATH"])
    if not gh:
        raise ReleaseImportError("Install GitHub CLI and configure GitHub access on the publishing VM.")
    try:
        completed = subprocess.run([gh, "auth", "token", "--hostname", "github.com"], cwd=home, env=env,
                                   stdin=subprocess.DEVNULL, capture_output=True, timeout=10, check=True)
        return validate_github_token(completed.stdout.decode("ascii").strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        raise ReleaseImportError("GitHub access is unavailable. Check the publishing VM's GitHub account settings.") from None


@contextmanager
def _response(path: str, accept: str, token: str, *, download: bool = False):
    url = "https://" + API_HOST + path
    for attempt in range(3):
        parsed = urlsplit(url)
        host = parsed.hostname
        allowed = {API_HOST} if attempt == 0 else DOWNLOAD_HOSTS
        if (parsed.scheme != "https" or host not in allowed or parsed.port not in (None, 443)
                or parsed.username or parsed.password or parsed.fragment):
            raise ReleaseImportError("GitHub returned an unsupported download address.")
        headers = {"User-Agent": "Basaltwater-Publishing", "Accept": accept}
        if attempt == 0 and token:
            headers["Authorization"] = "Bearer " + token
        endpoint = parsed.path + ("?" + parsed.query if parsed.query else "")
        connection = http.client.HTTPSConnection(host, timeout=30)
        try:
            connection.request("GET", endpoint, headers=headers)
            response = connection.getresponse()
            if download and response.status in {301, 302, 303, 307, 308}:
                url = response.getheader("Location", "")
                continue
            if response.status == 404 and path.endswith("/releases/latest"):
                raise ReleaseImportError("No latest published release is available. Check repository access or select a specific tag.")
            if response.status != 200:
                raise ReleaseImportError("GitHub could not serve this release asset. Check the tag, asset and repository access.")
            yield response
            return
        finally:
            connection.close()
    raise ReleaseImportError("GitHub returned too many download redirects.")


def download_release(home: Path, repository: str, tag: str, name: str, output: Path, *, private: bool) -> dict:
    token = _github_token(home) if private else ""
    endpoint = "/repos/" + repository + "/releases"
    selector = "/tags/" + quote(tag, safe="") if tag else "/latest"
    with _response(endpoint + selector, "application/vnd.github+json", token) as response:
        data = response.read(MAX_METADATA_BYTES + 1)
    if len(data) > MAX_METADATA_BYTES:
        raise ReleaseImportError("GitHub release metadata exceeds the size limit.")
    release = parse_json(data)
    if (not isinstance(release, dict) or release.get("draft") is not False
            or (release.get("tag_name") != tag if tag else release.get("prerelease") is not False)
            or not isinstance(release.get("assets"), list)):
        raise ReleaseImportError("Choose an asset from a published GitHub release.")
    try:
        published_tag = validate_release_tag(release.get("tag_name"))
    except ValueError:
        raise ReleaseImportError("The GitHub release tag is unsupported. Select another release.") from None
    matches = [item for item in release["assets"] if isinstance(item, dict) and item.get("name") == name]
    if len(matches) != 1 or matches[0].get("state") != "uploaded":
        raise ReleaseImportError("The named ZIP asset was not found in this release.")
    asset = matches[0]
    asset_id, size = asset.get("id"), asset.get("size")
    if type(asset_id) is not int or asset_id <= 0 or type(size) is not int or not 0 < size <= MAX_ARCHIVE_BYTES:
        raise ReleaseImportError("The GitHub asset must be a ZIP of at most 2 GiB.")
    try:
        expected = validate_release_sha256_digest(asset.get("digest"))
    except ValueError:
        raise ReleaseImportError("This GitHub asset needs a published SHA-256 digest.") from None
    sha = hashlib.sha256()
    count = 0
    deadline = time.monotonic() + 1800
    with _response(endpoint + f"/assets/{asset_id}", "application/octet-stream", token, download=True) as response, output.open("xb") as archive:
        while chunk := response.read1(1024 * 1024):
            count += len(chunk)
            if count > size or time.monotonic() > deadline:
                raise ReleaseImportError("The GitHub download exceeded its declared size or time limit.")
            archive.write(chunk)
            sha.update(chunk)
    if count != size or sha.hexdigest() != expected:
        raise ReleaseImportError("The downloaded GitHub asset did not match its declared size and SHA-256.")
    return {"kind": "github", "repository": repository, "tag": published_tag, "asset": name, "asset_id": asset_id, "sha256": expected}


def extract_zip(archive: Path, destination: Path) -> None:
    # Bound the central directory before ZipFile loads it into memory.
    # Multi-volume and ZIP64 layouts are excluded.
    with archive.open("rb") as stream:
        size = archive.stat().st_size
        stream.seek(max(0, size - 65577))
        tail = stream.read()
        end = tail.rfind(b"PK\x05\x06")
        if end < 0 or len(tail) - end < 22 or tail[max(0, end - 20):end].startswith(b"PK\x06\x07"):
            raise ReleaseImportError("Use a standard single-volume ZIP archive.")
        disk, directory_disk, disk_files, files, metadata, offset, comment = struct.unpack_from("<4H2IH", tail, end + 4)
        if (disk or directory_disk or disk_files != files or not 0 < files <= MAX_FILES or metadata > MAX_METADATA_BYTES
                or offset + metadata != size - len(tail) + end or end + 22 + comment != len(tail)):
            raise ReleaseImportError("The ZIP directory is invalid or exceeds the metadata or file limit.")
        with zipfile.ZipFile(stream) as zipped:
            seen = set()
            total = 0
            for info in zipped.infolist():
                if len(seen) >= MAX_FILES:
                    raise ReleaseImportError("The ZIP exceeds the file limit.")
                name = info.orig_filename.removesuffix("/")
                path = relative_path(name)
                if (path != name or "\\" in name or path in seen or len(path.encode()) > 1024
                        or any(part.endswith((" ", ".")) or ":" in part for part in path.split("/"))):
                    raise ReleaseImportError("The ZIP contains duplicate or invalid paths.")
                for part in path.split("/"):
                    validate_artifact_name(part)
                seen.add(path)
                mode = info.external_attr >> 16
                expected_type = stat.S_IFDIR if info.is_dir() else stat.S_IFREG
                if stat.S_IFMT(mode) not in {0, expected_type} or info.flag_bits & 1:
                    raise ReleaseImportError("The ZIP contains links, special files or encrypted files.")
                if info.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}:
                    raise ReleaseImportError("Use stored or deflated ZIP compression.")
                total += info.file_size
                if total > MAX_BYTES:
                    raise ReleaseImportError("The unpacked ZIP exceeds the artifact size limit.")
                output = destination / path
                if info.is_dir():
                    output.mkdir(mode=0o700, parents=True, exist_ok=True)
                else:
                    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    try:
                        with zipped.open(info) as source, output.open("xb") as target:
                            shutil.copyfileobj(source, target, length=1024 * 1024)
                            target.flush()
                            os.fchmod(target.fileno(), 0o700 if mode & 0o111 else 0o600)
                            os.fsync(target.fileno())
                    except zlib.error:
                        raise ReleaseImportError("The ZIP contains invalid compressed data.") from None
