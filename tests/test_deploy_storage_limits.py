"""Release transactions on a filesystem that runs out of bytes or inodes.

The parent starts this file in a private user and mount namespace, where an
unprivileged account can mount a small tmpfs. Mocked errors cannot show that
rollback itself needs an inode, or that a rejected tree still holds the space.
"""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from subprocess import CompletedProcess
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
NAMESPACE = ["unshare", "--user", "--map-root-user", "--mount"]
LIMITS = {"bytes": "size=256k,nr_inodes=4000", "inodes": "size=8m,nr_inodes=60"}
SOURCE = (None, "/site", "https://example.test/site.git", "new")


def _namespace_available(directory: str) -> bool:
    if sys.platform != "linux" or shutil.which("unshare") is None:
        return False
    try:
        return subprocess.run([*NAMESPACE, "mount", "-t", "tmpfs", "none", directory],
                              capture_output=True, timeout=10, check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


class TestReleaseStorageLimits(unittest.TestCase):
    def outcomes(self, scenario):
        with tempfile.TemporaryDirectory() as mount:
            if not _namespace_available(mount):
                self.skipTest("Unprivileged mount namespaces are unavailable")
            result = subprocess.run(
                [*NAMESPACE, sys.executable, "-B", str(Path(__file__).resolve()), mount, scenario],
                cwd=ROOT, capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def assert_recoverable(self, rows):
        self.assertEqual({row["live"] for row in rows}, {"new", "old"}, "The sweep must cross capacity")
        for row in rows:
            with self.subTest(**row):
                self.assertTrue(row["complete"])
                self.assertEqual(row["markers"], [])
                self.assertEqual(row["leftovers"], [])
                self.assertEqual(row["live"], "new" if row["error"] is None else "old")

    def test_static_release_of_any_size_activates_or_leaves_the_old_one_ready(self):
        self.assert_recoverable(self.outcomes("static"))

    def test_manifest_release_of_any_size_activates_or_leaves_the_old_one_ready(self):
        self.assert_recoverable(self.outcomes("manifest"))

    def test_service_that_fills_the_disk_gives_its_space_back_to_the_old_service(self):
        for row in self.outcomes("service"):
            with self.subTest(**row):
                self.assertEqual(row["error"], "RuntimeError: service did not become ready")
                self.assertEqual((row["live"], row["complete"]), ("old", True))
                self.assertEqual(row["restored_unit"], "old unit")
                self.assertEqual((row["markers"], row["leftovers"]), ([], []))


def _deploy(mount: Path, scenario: str, resource: str, amount: int) -> dict:
    """Replace a small release with one that adds pages or files."""
    import lib.deployment as deployment
    from lib.project_manifest import parse_manifest

    component = {"name": "site", "type": "static", "domain": "example.test", "output": "."}
    if scenario == "service":
        component = {"name": "api", "type": "service", "domain": "example.test", "exec": "/bin/true", "port": 8123}
    manifest = parse_manifest({"version": 1, "components": [component]})
    with tempfile.TemporaryDirectory() as scratch:
        source, units = Path(scratch) / "source", Path(scratch) / "units"
        source.mkdir()
        units.mkdir()
        (source / "index.html").write_text("new")
        if resource == "bytes":
            (source / "padding").write_bytes(b"x" * 4096 * amount)
        for index in range(amount if resource == "inodes" else 0):
            (source / f"file-{index}").touch()
        expected = {entry.name for entry in source.iterdir()}
        base = mount / "www"
        live = base / "site"
        live.mkdir(parents=True)
        (live / "index.html").write_text("old")
        orchestrator = deployment.DeploymentOrchestrator(base_dir=str(base))
        restored = base / "restored.service"

        def fill_disk(*_args):
            # Persistent service data survives rollback and keeps its space.
            with contextlib.suppress(OSError):
                for index in range(4000):
                    (base / ".basaltwater_shared" / "site" / f"data-{index}").write_bytes(b"x" * 4096)
            raise RuntimeError("service did not become ready")

        def restore_units(*_args):
            restored.write_text("old unit")

        with patch.object(deployment, "run", side_effect=lambda command, **_options:
                          CompletedProcess(command, 0, "", "")), \
                patch.object(deployment, "SYSTEMD_UNIT_DIR", str(units)), \
                patch.object(orchestrator, "_ensure_build_user"), \
                patch.object(orchestrator, "_prepare_build_toolchain"), \
                patch.object(orchestrator, "_stop_app_unit", return_value=True), \
                patch.object(orchestrator, "_install_service_component", side_effect=fill_disk), \
                patch.object(orchestrator, "_restore_app_units", side_effect=restore_units), \
                contextlib.redirect_stdout(io.StringIO()):
            error = None
            try:
                # The host storage preflight has its own tests and would refuse this mount.
                if scenario == "static":
                    type(orchestrator).deploy_from_archive.__wrapped__(orchestrator, str(source), *SOURCE)
                else:
                    type(orchestrator).deploy_manifest.__wrapped__(
                        orchestrator, manifest, str(source), *SOURCE, keep_source=True)
            except Exception as exc:
                error = f"{type(exc).__name__}: {str(exc)[:120]}"
        served = (live / "index.html").read_text()
        names = {entry.name for entry in live.iterdir()}
        return {
            "resource": resource, "amount": amount, "error": error, "live": served,
            "complete": names >= expected if served == "new" else names == {"index.html"},
            "markers": [entry.name for entry in (base / ".basaltwater_shared").rglob("*-operation.json")],
            "leftovers": [entry.name for entry in base.iterdir() if entry.name.startswith(".site.")],
            "restored_unit": restored.read_text() if restored.exists() else None,
        }


def _child(mount: str, scenario: str) -> None:
    sys.path.insert(0, str(ROOT))
    rows = []
    for resource, options in LIMITS.items():
        for amount in ([8, 20] if scenario == "service" else range(0, 66)):
            subprocess.run(["mount", "-t", "tmpfs", "-o", options, "none", mount], check=True)
            try:
                rows.append(_deploy(Path(mount), scenario, resource, amount))
            finally:
                subprocess.run(["umount", mount], check=True)
    print(json.dumps(rows))


if __name__ == "__main__":
    _child(*sys.argv[1:])
