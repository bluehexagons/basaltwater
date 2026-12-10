"""Root-owned Node LTS verified against the publisher's release checksums."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import platform
import posixpath
import re
import stat
import tarfile
import tempfile

from lib.atomic_io import rename_path_durable
from lib.concurrency import resource_lock
from lib.node_toolchain import is_supported_node, resolve_node_release
from lib.remote_utils import run
from lib.setup_directories import directory_fd
from lib.validation import validate_filesystem_path


SERVICE_NODE_PARENT = "/opt/basaltwater-node"
SERVICE_NODE_ROOT = f"{SERVICE_NODE_PARENT}/current"
SERVICE_NODE = f"{SERVICE_NODE_ROOT}/bin/node"
SERVICE_NPM_CLI = f"{SERVICE_NODE_ROOT}/lib/node_modules/npm/bin/npm-cli.js"
NODE_ARCHITECTURES = {"x86_64": "x64", "aarch64": "arm64"}
_RELEASE_DIRECTORY = re.compile(r"v[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}")
MAX_ARCHIVE_BYTES = 128 * 1024 * 1024


def node_environment() -> dict[str, str]:
    """Keep host trust settings while excluding Node module/preload injection."""
    environment = {key: value for key, value in os.environ.items()
                   if key not in {"NODE_OPTIONS", "NODE_PATH"} and not key.lower().startswith("npm_config_")}
    environment["PATH"] = os.pathsep.join((str(Path(SERVICE_NODE).parent), os.defpath))
    return environment


def _root_owned_path(path: Path, *, directory: bool = False) -> None:
    validate_filesystem_path(str(path), must_exist=True)
    for current in (path, *path.parents):
        metadata = current.lstat()
        expected_type = stat.S_ISDIR if current != path or directory else stat.S_ISREG
        if (not expected_type(metadata.st_mode) or metadata.st_uid != 0
                or stat.S_IMODE(metadata.st_mode) & 0o022):
            raise RuntimeError(f"Service Node path must be root-owned and not writable by others: {current}")


def _verify_runtime(root: Path, version: str) -> None:
    if not _RELEASE_DIRECTORY.fullmatch(version) or not is_supported_node(version):
        raise RuntimeError(f"Unsupported service Node release: {version!r}")
    executable = root / "bin/node"
    _root_owned_path(executable)
    _root_owned_path(root / "lib/node_modules/npm/bin/npm-cli.js")
    result = run([str(executable), "--version"], capture_output=True, env=node_environment(), timeout=10)
    if result.stdout.strip() != version:
        raise RuntimeError(f"Service Node requires {version}; found {result.stdout.strip()!r}")


def verify_service_node() -> str:
    """Verify the installed release offline before running managed tools."""
    link = Path(SERVICE_NODE_ROOT)
    _root_owned_path(link.parent, directory=True)
    metadata = link.lstat()
    if not stat.S_ISLNK(metadata.st_mode) or metadata.st_uid != 0:
        raise RuntimeError(f"Service Node requires a root-owned release link: {link}")
    version = os.readlink(link)
    _verify_runtime(link.parent / version, version)
    return version


def _extract_node_archive(archive_path: Path, destination: Path, *, digest: str, member_root: str) -> Path:
    """Validate bytes and archive paths before making any executable available."""
    with archive_path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise RuntimeError("Service Node archive checksum verification failed")
    with tarfile.open(archive_path, "r:xz") as archive:
        for member in archive.getmembers():
            parts = Path(member.name).parts
            if (not parts or parts[0] != member_root or ".." in parts
                    or not (member.isfile() or member.isdir() or member.issym())):
                raise RuntimeError(f"Unsafe service Node archive member: {member.name}")
            if member.issym():
                target = posixpath.normpath(posixpath.join(posixpath.dirname(member.name), member.linkname))
                if target != member_root and not target.startswith(member_root + "/"):
                    raise RuntimeError(f"Escaping service Node archive link: {member.name}")
        # The data filter also rejects absolute/escaping link targets and strips
        # unsafe ownership/mode metadata. Extraction is into a private directory.
        archive.extractall(destination, filter="data")
    root = destination / member_root
    for executable in (root / "bin/node", root / "lib/node_modules/npm/bin/npm-cli.js"):
        if executable.is_symlink() or not executable.is_file():
            raise RuntimeError(f"Service Node archive is missing a regular executable: {executable.name}")
    for current, directories, files in os.walk(root, followlinks=False):
        for name in [*directories, *files]:
            path = Path(current) / name
            if not path.is_symlink():
                path.chmod(stat.S_IMODE(path.stat().st_mode) & ~0o022)
    return root


def _download(url: str, path: Path, *, maximum: int) -> None:
    run(["/usr/bin/curl", "-q", "--fail", "--silent", "--show-error", "--proto", "=https",
         "--connect-timeout", "15", "--max-time", "180", "--max-filesize", str(maximum),
         "--output", str(path), url], env=node_environment(), timeout=185)


def _release_checksum(manifest: Path, filename: str) -> str:
    matches = [parts[0] for line in manifest.read_text(encoding="ascii").splitlines()
               if len(parts := line.split()) == 2 and parts[1] == filename]
    if len(matches) != 1 or not re.fullmatch(r"[0-9a-f]{64}", matches[0]):
        raise RuntimeError(f"Official Node checksum manifest has no unique SHA-256 for {filename}")
    return matches[0]


def install_service_node() -> bool:
    """Verify and activate the latest supported LTS release beside distro Node."""
    if os.geteuid() != 0:
        raise RuntimeError("Service Node provisioning requires root-owned setup")
    try:
        architecture = NODE_ARCHITECTURES[platform.machine()]
    except KeyError as exc:
        raise RuntimeError("Service Node supports Linux x86_64 and aarch64") from exc
    if platform.system() != "Linux":
        raise RuntimeError("Service Node provisioning requires Linux")
    parent = Path(SERVICE_NODE_PARENT)
    with directory_fd(str(parent), create=True, exact_create_mode=True):
        _root_owned_path(parent, directory=True)
    with resource_lock("service-node", str(parent)):
        current = verify_service_node() if os.path.lexists(SERVICE_NODE_ROOT) else None
        version = resolve_node_release("lts/*")
        if current and tuple(map(int, current[1:].split("."))) >= tuple(map(int, version[1:].split("."))):
            return False
        destination = parent / version
        with tempfile.TemporaryDirectory(prefix=".node-stage-", dir=parent) as temporary:
            stage = Path(temporary)
            if os.path.lexists(destination):
                _verify_runtime(destination, version)
            else:
                archive_root = f"node-{version}-linux-{architecture}"
                filename = f"{archive_root}.tar.xz"
                base = f"https://nodejs.org/dist/{version}"
                manifest = stage / "SHASUMS256.txt"
                archive = stage / filename
                _download(f"{base}/{manifest.name}", manifest, maximum=64 * 1024)
                digest = _release_checksum(manifest, filename)
                _download(f"{base}/{filename}", archive, maximum=MAX_ARCHIVE_BYTES)
                extracted = _extract_node_archive(archive, stage, digest=digest, member_root=archive_root)
                extracted.chmod(0o755)
                _verify_runtime(extracted, version)
                rename_path_durable(str(extracted), str(destination))
            link = stage / "current"
            link.symlink_to(version)
            rename_path_durable(str(link), SERVICE_NODE_ROOT)
        return True
