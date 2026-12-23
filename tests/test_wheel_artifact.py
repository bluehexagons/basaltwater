"""Tests for isolated wheel construction and artifact validation."""

from __future__ import annotations

import io
import os
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from scripts import check_wheel_artifact


class WheelArtifactTest(unittest.TestCase):
    @staticmethod
    def _write_wheel(path: Path, *extra_paths: str) -> None:
        with zipfile.ZipFile(path, "w") as archive:
            for name in (*check_wheel_artifact.REQUIRED_WHEEL_PATHS, *check_wheel_artifact._skill_paths()):
                archive.writestr(name, "")
            for name in extra_paths:
                archive.writestr(name, "generated")

    def test_rejects_generated_python_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            wheel = Path(temporary_dir) / "basaltwater.whl"
            self._write_wheel(
                wheel,
                "lib/__pycache__/config.cpython-313.pyc",
            )

            with self.assertRaisesRegex(RuntimeError, "generated Python artifacts"):
                check_wheel_artifact._check_wheel_contents(wheel)

    def test_checks_nested_skill_resources_and_rejects_retired_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.object(check_wheel_artifact, "ROOT", Path(directory)):
            root = Path(directory)
            wheel = root / "test.whl"
            skill = root / "common/agent_skills/example"
            reference = skill / "references/nested/guide.md"
            reference.parent.mkdir(parents=True)
            (skill / "SKILL.md").write_text("instructions")
            (skill / "__pycache__").mkdir()
            (skill / "__pycache__/helper.pyc").write_bytes(b"cache")
            self._write_wheel(wheel)
            check_wheel_artifact._check_wheel_contents(wheel)
            reference.write_text("new procedure")
            with self.assertRaisesRegex(RuntimeError, "missing required runtime files.*nested/guide.md"):
                check_wheel_artifact._check_wheel_contents(wheel)
            self._write_wheel(wheel)
            check_wheel_artifact._check_wheel_contents(wheel)
            reference.unlink()
            with self.assertRaisesRegex(RuntimeError, "unexpected skill files.*nested/guide.md"):
                check_wheel_artifact._check_wheel_contents(wheel)

    def test_rejects_missing_runtime_modules(self) -> None:
        for missing in ("lib/agent/models.py", "lib/agent/skill_catalog.py", "desktop/preflight.py",
                        "desktop/coordinates.py", "desktop/receipts.py", "desktop/pointer_gestures.py",
                        "desktop/run_checkpoint.py"):
            with self.subTest(missing=missing), tempfile.TemporaryDirectory() as directory:
                wheel = Path(directory) / "basaltwater.whl"
                with zipfile.ZipFile(wheel, "w") as archive:
                    for name in (*check_wheel_artifact.REQUIRED_WHEEL_PATHS, *check_wheel_artifact._skill_paths()):
                        if name != missing:
                            archive.writestr(name, "")
                with self.assertRaisesRegex(RuntimeError, "missing required runtime files") as error:
                    check_wheel_artifact._check_wheel_contents(wheel)
                self.assertIn(missing, str(error.exception))

    def test_build_output_is_quiet_on_success_and_replayed_on_failure(self) -> None:
        for code in (0, 7):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as directory:
                captured_out, captured_err = io.StringIO(), io.StringIO()

                def run(command, **kwargs):
                    self.assertEqual(kwargs["stderr"], subprocess.STDOUT)
                    kwargs["stdout"].write("compiler evidence\n")
                    if code:
                        raise subprocess.CalledProcessError(code, command)

                with (
                    patch.object(check_wheel_artifact.subprocess, "run", side_effect=run),
                    redirect_stdout(captured_out), redirect_stderr(captured_err),
                ):
                    if code:
                        with self.assertRaises(subprocess.CalledProcessError) as error:
                            check_wheel_artifact._run_quietly(["mock-build"], cwd=Path(directory))
                        self.assertEqual(error.exception.returncode, code)
                    else:
                        check_wheel_artifact._run_quietly(["mock-build"], cwd=Path(directory))
                self.assertEqual(captured_out.getvalue(), "")
                self.assertEqual(captured_err.getvalue(), "compiler evidence\n" if code else "")

    def test_build_uses_clean_temporary_source_copy(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir) / "checkout"
            work = Path(temporary_dir) / "work"
            package = root / "common"
            package.mkdir(parents=True)
            (package / "module.py").write_text("VALUE = 1\n", encoding="utf-8")
            (root / "panel-client" / "node_modules").mkdir(parents=True)
            (root / "build").mkdir()
            (root / "build" / "stale.pyc").write_bytes(b"stale")
            for name in (".coverage", ".coverage.host.123.random", ".coverage-journal", ".coverage-wal"):
                (root / name).write_bytes(b"changing coverage data")
            (root / ".coveragerc").write_text("[run]\nbranch = True\n", encoding="utf-8")
            cache = package / "__pycache__"
            cache.mkdir()
            (cache / "module.pyc").write_bytes(b"cache")
            work.mkdir()
            observed_source: Path | None = None

            def build(command: list[str], **kwargs: object) -> None:
                nonlocal observed_source
                observed_source = Path(command[-1])
                self.assertEqual(Path(str(kwargs["cwd"])), observed_source)
                if sys.platform == "linux":
                    self.assertEqual(kwargs["env"]["TMPDIR"], str(work))
                output_dir = Path(command[command.index("--outdir") + 1])
                output_dir.mkdir(parents=True)
                self._write_wheel(output_dir / "basaltwater.whl")

            with (
                patch.object(check_wheel_artifact, "ROOT", root),
                patch.object(check_wheel_artifact.subprocess, "run", side_effect=build),
            ):
                wheel = check_wheel_artifact._build_wheel(work / "dist")

            self.assertEqual(wheel.name, "basaltwater.whl")
            if observed_source is None:
                self.fail("Build command did not receive the temporary source path")
            self.assertTrue((observed_source / "common" / "module.py").is_file())
            self.assertFalse((observed_source / "build/stale.pyc").exists())
            self.assertTrue((observed_source / "build/lib/common/agent_skills/retired/SKILL.md").is_file())
            self.assertTrue((observed_source / "common/agent_skills/wheel-fixture/scripts/__pycache__/helper.pyc").is_file())
            self.assertFalse((observed_source / "panel-client" / "node_modules").exists())
            self.assertFalse((observed_source / "common" / "__pycache__").exists())
            self.assertEqual(list(observed_source.glob(".coverage*")), [observed_source / ".coveragerc"])
            self.assertNotEqual(os.path.realpath(observed_source), os.path.realpath(root))

    @unittest.skipUnless(sys.platform == "linux", "Linux wheel scratch default")
    def test_main_uses_and_cleans_scoped_linux_scratch(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wheel = root / "basaltwater.whl"
            self._write_wheel(wheel)
            for override in ("", str(root)):
                with self.subTest(override=override):
                    expected = override or "/var/tmp"
                    with (
                        patch.dict(os.environ, {"TMPDIR": override}),
                        patch.object(sys, "argv", ["check_wheel_artifact", str(wheel)]),
                        patch.object(check_wheel_artifact, "_smoke_installed_wheel") as smoke,
                        patch.object(tempfile, "TemporaryDirectory", wraps=tempfile.TemporaryDirectory) as scratch,
                        redirect_stdout(io.StringIO()),
                    ):
                        self.assertEqual(check_wheel_artifact.main(), 0)
                    scratch.assert_called_once_with(prefix="basaltw-wheel-", dir=expected)
                    self.assertFalse(smoke.call_args.args[1].exists())


if __name__ == "__main__":
    unittest.main()
