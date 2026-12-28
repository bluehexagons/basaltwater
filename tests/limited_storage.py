"""Run a test scenario against filesystems that really run out of space.

An unprivileged account can mount a small tmpfs inside its own user and mount
namespace. Everything there disappears with the process, and nothing outside
the private mounts changes. Hosts that refuse such namespaces skip the tests.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import importlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
LIMITED = Path("/limited")
_NAMESPACE = ["unshare", "--user", "--map-root-user", "--mount"]


def _mount(*arguments: str) -> None:
    subprocess.run(["mount", *arguments], check=True)


def outcomes(test: unittest.TestCase, module: str, *arguments: str) -> list[dict]:
    """Return the rows from ``module.limited_storage_rows()`` in a namespace."""
    if sys.platform != "linux" or shutil.which("unshare") is None:
        test.skipTest("Linux mount namespaces are unavailable")
    with tempfile.TemporaryDirectory() as directory:
        probe = subprocess.run([*_NAMESPACE, "mount", "-t", "tmpfs", "none", directory],
                               capture_output=True, timeout=10, check=False)
        if probe.returncode != 0:
            test.skipTest("Unprivileged mount namespaces are unavailable")
        result = subprocess.run(
            [*_NAMESPACE, sys.executable, "-B", str(Path(__file__).resolve()), directory, module, *arguments],
            capture_output=True, text=True, timeout=60, check=False)
    test.assertEqual(result.returncode, 0, result.stderr)
    return json.loads(result.stdout)


@contextmanager
def limited_filesystem(options: str) -> Iterator[Path]:
    """Mount a new tmpfs with the given size and inode limits."""
    _mount("-t", "tmpfs", "-o", options, "none", str(LIMITED))
    try:
        yield LIMITED
    finally:
        subprocess.run(["umount", str(LIMITED)], check=True)


@contextmanager
def nearly_full(mount: Path, resource: str, free: int) -> Iterator[None]:
    """Leave only this many free pages or inodes until the block ends."""
    ballast = mount / "ballast"
    ballast.mkdir(mode=0o700)
    usage = os.statvfs(mount)
    if resource == "bytes":
        (ballast / "data").write_bytes(b"x" * usage.f_frsize * max(0, usage.f_bavail - free))
    else:
        for index in range(max(0, usage.f_ffree - free)):
            (ballast / str(index)).touch()
    try:
        yield
    finally:
        shutil.rmtree(ballast)


def _enter_private_root(directory: str) -> None:
    """Keep every path, below a root directory the mapped account owns.

    Protected stores reject ancestors with foreign owners, and the host's own
    root directory looks foreign from inside a user namespace.
    """
    _mount("-t", "tmpfs", "-o", "mode=755", "none", directory)
    root = Path(directory)
    for entry in Path("/").iterdir():
        target = root / entry.name
        if entry.is_symlink():
            target.symlink_to(os.readlink(entry))
        elif entry.is_dir():
            target.mkdir()
            _mount("--rbind", str(entry), str(target))
    for name in (LIMITED.name, "scratch"):
        (root / name).mkdir(mode=0o700)
    os.chroot(directory)
    os.chdir(ROOT)
    os.environ["TMPDIR"] = tempfile.tempdir = "/scratch"


if __name__ == "__main__":
    _enter_private_root(sys.argv[1])
    sys.path.insert(0, str(ROOT))
    rows = importlib.import_module(sys.argv[2]).limited_storage_rows(*sys.argv[3:])
    print(json.dumps(rows))
