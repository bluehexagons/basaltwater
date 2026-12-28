"""Release transactions on a filesystem that runs out of bytes or inodes.

Mocked errors cannot show that rollback itself needs an inode, or that a
rejected tree still holds the space.
"""

from __future__ import annotations

import contextlib
import io
from pathlib import Path
import tempfile
import unittest
from subprocess import CompletedProcess
from unittest.mock import patch

import lib.deployment as deployment
from lib.atomic_io import exchange_paths
from lib.project_manifest import parse_manifest
from tests.limited_storage import limited_filesystem, outcomes

LIMITS = {"bytes": "size=256k,nr_inodes=4000", "inodes": "size=8m,nr_inodes=60"}
ACTIVATIONS = ("one swap", "two renames")
SOURCE = (None, "/site", "https://example.test/site.git", "new")


class TestReleaseStorageLimits(unittest.TestCase):
    def assert_recoverable(self, rows):
        self.assertEqual({row["live"] for row in rows}, {"new", "old"}, "The sweep must cross capacity")
        for row in rows:
            with self.subTest(**row):
                self.assertTrue(row["complete"])
                self.assertEqual(row["markers"], [])
                self.assertEqual(row["leftovers"], [])
                self.assertEqual(row["live"], "new" if row["error"] is None else "old")

    def test_static_release_of_any_size_activates_or_leaves_the_old_one_ready(self):
        for activation in ACTIVATIONS:
            self.assert_recoverable(outcomes(self, __name__, "static", activation))

    def test_manifest_release_of_any_size_activates_or_leaves_the_old_one_ready(self):
        for activation in ACTIVATIONS:
            self.assert_recoverable(outcomes(self, __name__, "manifest", activation))

    def test_service_that_fills_the_disk_gives_its_space_back_to_the_old_service(self):
        for row in outcomes(self, __name__, "service"):
            with self.subTest(**row):
                self.assertEqual(row["error"], "RuntimeError: service did not become ready")
                self.assertEqual((row["live"], row["complete"]), ("old", True))
                self.assertEqual(row["restored_unit"], "old unit")
                self.assertEqual((row["markers"], row["leftovers"]), ([], []))


def _deploy(mount: Path, scenario: str, activation: str, resource: str, amount: int) -> dict:
    """Replace a small release with one that adds pages or files."""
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

        def exchange(first, second):
            return activation == ACTIVATIONS[0] and exchange_paths(first, second)

        def restore_units(*_args):
            restored.write_text("old unit")

        with patch.object(deployment, "run", side_effect=lambda command, **_options:
                          CompletedProcess(command, 0, "", "")), \
                patch.object(deployment, "SYSTEMD_UNIT_DIR", str(units)), \
                patch.object(deployment, "exchange_paths", side_effect=exchange), \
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
            "activation": activation, "resource": resource, "amount": amount, "error": error, "live": served,
            "complete": names >= expected if served == "new" else names == {"index.html"},
            "markers": [entry.name for entry in (base / ".basaltwater_shared").rglob("*-operation.json")],
            "leftovers": [entry.name for entry in base.iterdir() if entry.name.startswith(".site.")],
            "restored_unit": restored.read_text() if restored.exists() else None,
        }


def limited_storage_rows(scenario: str, activation: str = ACTIVATIONS[0]) -> list[dict]:
    rows = []
    for resource, options in LIMITS.items():
        for amount in ([8, 20] if scenario == "service" else range(0, 66)):
            with limited_filesystem(options) as mount:
                rows.append(_deploy(mount, scenario, activation, resource, amount))
    return rows
