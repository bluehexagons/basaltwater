"""Tests for generic static-site publication on the internal HTTPS host."""

from __future__ import annotations

import argparse
import contextlib
import io
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from common.service_tools import static_web_publish
from common.service_tools import basaltwater_web
from lib import static_publication
from lib.remote_utils import CommandTimeoutError


def _args(project: str, **overrides: object) -> argparse.Namespace:
    values: dict[str, object] = {
        "profile": "static",
        "preset": None,
        "debug": False,
        "no_precompress": False,
        "json": False,
        "build_timeout": 3600,
        "build_script": "build",
        "no_build": True,
        "no_install": False,
        "open": False,
        "output": "dist",
        "project_option": project,
        "project_positional": None,
        "site": "demo",
    }
    values.update(overrides)
    return argparse.Namespace(**values)


class TestStaticWebPublish(unittest.TestCase):
    def setUp(self) -> None:
        for module in (static_publication, static_web_publish):
            self.enterContext(patch.object(module, "source_state", return_value={"commit": "a" * 40, "dirty": False}))
        self.https_worker = self.enterContext(patch.object(
            static_publication, "run_streamed", side_effect=self._run_https_worker,
        ))
        self.environment = {"PATH": "/selected/node/bin:/usr/bin", "PROJECT_SETTING": "retained"}
        self.select_node = self.enterContext(patch.object(
            static_web_publish, "select_node",
            return_value=Mock(environment=Mock(return_value=self.environment)),
        ))

    @staticmethod
    def _run_https_worker(_command, *, input_data, on_output, **_kwargs):
        with patch.object(static_publication.ssl, "create_default_context"):
            for result in static_publication._served_hashes(**json.loads(input_data)):
                on_output(json.dumps(result) + "\n")
        return 0

    def test_successful_godot_command_with_incomplete_output_keeps_previous_site(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "project.godot").write_text("[application]\n", encoding="utf-8")
            sites = root / "sites"
            destination = sites / "agent" / "demo"
            destination.mkdir(parents=True)
            (destination / "index.html").write_text("previous game", encoding="utf-8")
            static_web_publish._write_godot_profile(str(destination))

            def export(command, **_kwargs):
                entrypoint = Path(command[-1])
                entrypoint.write_text("partial build", encoding="utf-8")
                return SimpleNamespace(returncode=0)

            with (
                patch.object(static_web_publish, "SITES_ROOT", str(sites)),
                patch.object(static_web_publish, "_base_url", return_value=None),
                patch.object(static_web_publish, "_current_account", return_value=SimpleNamespace(
                    pw_name="agent", pw_uid=os.getuid(),
                )),
                patch.object(static_web_publish.godot_web_publish, "run", side_effect=export),
            ):
                with self.assertRaisesRegex(RuntimeError, "Godot export missing index.js"):
                    static_web_publish.publish(_args(
                        directory, profile="godot", no_build=False, output=None, build_script=None,
                    ))
            self.assertEqual((destination / "index.html").read_text(encoding="utf-8"), "previous game")
            self.assertEqual(sorted(path.name for path in destination.parent.iterdir()), [
                ".basaltwater-demo.lock", "demo",
            ])

    def test_godot_site_cli_publishes_prebuilt_export_and_verifies_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "project" / "web"
            output.mkdir(parents=True)
            for name, contents in {
                "index.html": b"game", "index.js": b"loader",
                "index.wasm": b"\x00asm", "index.pck": b"GDPC",
            }.items():
                (output / name).write_bytes(contents)
            sites = root / "sites"
            user_sites = sites / "agent"
            user_sites.mkdir(parents=True)
            account = SimpleNamespace(pw_name="agent", pw_uid=os.getuid())
            with (
                patch.object(static_web_publish, "SITES_ROOT", str(sites)),
                patch.object(static_web_publish, "_current_account", return_value=account),
                patch.object(basaltwater_web, "_site_account", return_value=account),
                patch.object(static_web_publish, "_base_url", return_value="https://vm.test:8443"),
                patch.object(static_web_publish.godot_web_publish, "run") as export,
            ):
                def invoke(*argv, expected_status=0):
                    stdout = io.StringIO()
                    with contextlib.redirect_stdout(stdout):
                        status = basaltwater_web.main([*argv, "--json"])
                    self.assertEqual(status, expected_status, stdout.getvalue())
                    return json.loads(stdout.getvalue())

                publish_args = (
                    "publish", "site", "demo", "--profile", "godot", "--project",
                    str(output.parent), "--no-build", "--output", "web",
                )
                result = invoke(*publish_args)
                self.assertEqual(result["url"], "https://vm.test:8443/sites/agent/demo/")
                self.assertEqual(result["metadata"]["profile"], "godot")
                self.assertEqual(result["precompressed"], ["index.pck.gz", "index.wasm.gz"])
                with patch.object(static_web_publish.tempfile, "mkdtemp", side_effect=AssertionError("staging allocated")):
                    repeated = invoke(*publish_args)
                self.assertTrue(repeated["unchanged"])
                self.assertFalse(repeated["replaced"])
                self.assertEqual(repeated["metadata"], result["metadata"])
                self.assertEqual(invoke("site", "list")["sites"][0]["profile"], "godot")
                verify_args = ("site", "verify", "demo", "--local-only",
                               "--project", str(output.parent))
                verified = invoke(*verify_args)
                self.assertTrue(verified["ok"])
                self.assertFalse(verified["build_performed"])
                self.assertEqual(verified["artifacts"], 6)
                (output / "index.wasm").write_bytes(b"\x00asmchanged")
                mismatch = invoke(*verify_args, expected_status=1)
                self.assertEqual([issue["component"] for issue in mismatch["issues"]], ["local_build"])
                (output / "index.wasm").write_bytes(b"\x00asm")
                (user_sites / "demo" / "index.wasm.gz").write_bytes(b"damaged gzip")
                mismatch = invoke(*verify_args, expected_status=1)
                self.assertEqual([issue["component"] for issue in mismatch["issues"]], ["publication"])
                self.assertTrue(invoke(*publish_args)["replaced"])
                self.assertTrue(invoke(*verify_args)["ok"])
                self.assertTrue(invoke(*publish_args, "--no-precompress")["replaced"])
                self.assertFalse((user_sites / "demo" / "index.wasm.gz").exists())
                self.assertTrue(invoke("site", "remove", "demo", "--yes")["removed"])
                self.assertFalse((user_sites / "demo").exists())
                export.assert_not_called()
                self.select_node.assert_not_called()

    def test_publish_can_verify_the_activated_site_and_report_a_served_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "project" / "dist"
            output.mkdir(parents=True)
            (output / "index.html").write_text("demo")
            (output / "script.js").write_text("console.log('demo')")
            sites = root / "sites"
            (sites / "agent").mkdir(parents=True)
            destination = sites / "agent" / "demo"
            account = SimpleNamespace(pw_name="agent", pw_uid=os.getuid())
            url = "https://vm.test:8443/sites/agent/demo/"

            def served_hash(artifact_url, _size, _deadline, *, opener):
                self.assertTrue(artifact_url.startswith(url))
                self.assertTrue((destination / static_publication.RECEIPT_FILE).is_file())
                return static_publication._hash_file(str(destination / artifact_url.removeprefix(url)))

            command = ["publish", "site", "demo", "--project", str(output.parent), "--no-build", "--verify", "--json"]
            with (
                patch.object(static_web_publish, "SITES_ROOT", str(sites)),
                patch.object(static_web_publish, "_current_account", return_value=account),
                patch.object(static_web_publish, "_base_url", return_value="https://vm.test:8443"),
                patch.object(static_publication, "_served_hash", side_effect=served_hash) as served,
            ):
                with contextlib.redirect_stdout(stream := io.StringIO()):
                    self.assertEqual(basaltwater_web.main([*command, "--verify-timeout", "301"]), 2)
                self.assertFalse(destination.exists())
                served.assert_not_called()
                with contextlib.redirect_stdout(stream := io.StringIO()):
                    self.assertEqual(basaltwater_web.main(command), 0)
                verified = json.loads(stream.getvalue())
                self.assertTrue(verified["published"])
                self.assertEqual(verified["verification"]["served_artifacts_checked"], 2)
                self.assertEqual(verified["verification"]["source"]["commit"], "a" * 40)
                self.assertTrue(verified["verification"]["source_matches"])
                served.side_effect = OSError("fixture unavailable")
                (output / "index.html").write_text("replacement")
                with contextlib.redirect_stdout(stream := io.StringIO()):
                    self.assertEqual(basaltwater_web.main(command), 1)
                failed = json.loads(stream.getvalue())
                with (patch.object(static_web_publish, "_base_url", return_value=None),
                      contextlib.redirect_stdout(stream := io.StringIO())):
                    self.assertEqual(basaltwater_web.main(command), 1)
                no_url = json.loads(stream.getvalue())
                served.side_effect = served_hash
                with (patch.object(static_web_publish, "write_user_catalog", side_effect=OSError("catalog unavailable")),
                      contextlib.redirect_stdout(stream := io.StringIO())):
                    self.assertEqual(basaltwater_web.main(command), 1)
                catalog = json.loads(stream.getvalue())
            self.assertTrue(failed["published"])
            self.assertTrue(failed["replaced"])
            self.assertFalse(failed["ok"])
            self.assertEqual(failed["verification"]["issue"], "served_artifact_unavailable")
            self.assertEqual((destination / "index.html").read_text(), "replacement")
            self.assertTrue(no_url["published"])
            self.assertEqual(no_url["verification"]["issue"], "publication_url_unavailable")
            self.assertEqual(no_url["verification"]["source"]["commit"], "a" * 40)
            self.assertTrue(catalog["published"])
            self.assertTrue(catalog["verification"]["ok"])
            self.assertEqual(catalog["catalog_error"], "catalog unavailable")

    def test_build_that_spans_a_revision_change_leaves_source_unverified(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "project"
            output = project / "dist"
            output.mkdir(parents=True)
            sites = root / "sites"
            (sites / "agent").mkdir(parents=True)
            account = SimpleNamespace(pw_name="agent", pw_uid=os.getuid())
            with (
                patch.object(static_web_publish, "SITES_ROOT", str(sites)),
                patch.object(static_web_publish, "_current_account", return_value=account),
                patch.object(static_web_publish, "_base_url", return_value=None),
                patch.object(static_web_publish, "source_state", return_value={"commit": "a" * 40, "dirty": False}) as before,
                patch.object(static_publication, "source_state") as after,
            ):
                def build(*_args, **_kwargs):
                    before.assert_called_once_with(str(project))
                    (output / "index.html").write_text("built during revision change")
                    after.return_value = {"commit": "b" * 40, "dirty": False}

                with patch.object(static_web_publish, "_run_project_build", side_effect=build):
                    self.assertTrue(static_web_publish.publish(_args(str(project), no_build=False))["ok"])
                result = static_web_publish.verify_site(argparse.Namespace(
                    name="demo", project=str(project), output=None, local_only=True, timeout=60,
                ))
            self.assertTrue(result["ok"])
            self.assertTrue(result["build_performed"])
            self.assertIsNone(result["source"]["commit"])
            self.assertIsNone(result["source_matches"])
            self.assertIn("source_revision_unavailable", result["warnings"])

    def test_migration_retries_rename_and_keeps_existing_sites(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            legacy = root / "games" / "agent" / "demo"
            legacy.mkdir(parents=True)
            (legacy / "index.html").write_text("existing game")
            (legacy / "index.wasm").write_bytes(b"\x00asm")
            second_legacy = legacy.with_name("demo-godot")
            second_legacy.mkdir()
            (second_legacy / "index.html").write_text("second game")
            static_publication.write_receipt(
                str(second_legacy), directory, output=None, published_at="2026-01-01T00:00:00Z", built=True,
            )
            original_receipt = (second_legacy / static_publication.RECEIPT_FILE).read_bytes()
            (legacy / static_web_publish.METADATA_FILE).write_text(json.dumps({
                "game": "demo", "title": "Legacy game",
                "published_at": "2026-01-01T00:00:00Z", "project": "/private/project",
            }))
            existing = root / "sites" / "agent" / "demo"
            existing.mkdir(parents=True)
            (existing / "index.html").write_text("existing site")
            migrated = existing.with_name("demo-godot-2")
            account = SimpleNamespace(pw_name="agent", pw_uid=os.getuid())
            with (
                patch.object(static_web_publish, "LEGACY_GAMES_ROOT", str(root / "games")),
                patch.object(static_web_publish, "SITES_ROOT", str(root / "sites")),
                patch.object(static_web_publish, "_current_account", return_value=account),
                patch.object(static_web_publish, "_base_url", return_value="https://vm.test:8443"),
            ):
                rename = os.rename

                def interrupt_second_game(source, destination):
                    if Path(source) == second_legacy:
                        raise OSError("interrupted move")
                    rename(source, destination)

                with patch.object(os, "rename", side_effect=interrupt_second_game):
                    with self.assertRaisesRegex(OSError, "interrupted move"):
                        static_web_publish.migrate_legacy_sites()
                self.assertTrue(second_legacy.is_dir())
                self.assertEqual((second_legacy / static_publication.RECEIPT_FILE).read_bytes(), original_receipt)
                self.assertFalse(legacy.exists())
                self.assertIn('href="demo-godot-2/"', (migrated.parent / "index.html").read_text())
                self.assertEqual(static_web_publish.migrate_legacy_sites(), [
                    "https://vm.test:8443/sites/agent/demo-godot/",
                ])
                self.assertEqual(static_web_publish.migrate_legacy_sites(), [])
                records = static_web_publish.list_sites(account)
                verified = static_web_publish.verify_site(argparse.Namespace(
                    name="demo-godot", project=directory, output=None, local_only=True, timeout=60,
                ))
                migrated_without_revision = static_web_publish.verify_site(argparse.Namespace(
                    name="demo-godot-2", project=None, output=None, local_only=True, timeout=60,
                ))
            self.assertTrue(verified["ok"])
            self.assertTrue(verified["source_matches"])
            self.assertTrue(verified["build_performed"])
            self.assertEqual(verified["source"], {"commit": "a" * 40, "dirty": False})
            self.assertTrue(migrated_without_revision["ok"])
            self.assertIsNone(migrated_without_revision["source_matches"])
            self.assertEqual(migrated_without_revision["warnings"], ["source_revision_unavailable"])
            self.assertEqual(
                (existing.with_name("demo-godot") / static_publication.RECEIPT_FILE).read_bytes(),
                original_receipt,
            )
            self.assertEqual((existing / "index.html").read_text(), "existing site")
            self.assertEqual((migrated / "index.html").read_text(), "existing game")
            self.assertEqual((existing.with_name("demo-godot") / "index.html").read_text(), "second game")
            self.assertFalse(legacy.exists())
            self.assertEqual([(x["site"], x["profile"]) for x in records], [
                ("demo", "static"), ("demo-godot", "godot"), ("demo-godot-2", "godot"),
            ])
            self.assertNotIn("project", records[2])
            self.assertEqual(records[2]["published_at"], "2026-01-01T00:00:00Z")
            receipt = static_publication.read_receipt(str(migrated))
            self.assertEqual(receipt["source"], {"commit": None, "dirty": None})
            self.assertEqual(set(receipt["artifacts"]), {"index.html", "index.wasm"})
            self.assertIn('href="demo-godot-2/"', (migrated.parent / "index.html").read_text())

    def test_migration_retains_snapshot_above_receipt_limits(self) -> None:
        for limit, value in (("MAX_ARTIFACTS", 1), ("MAX_RECEIPT_BYTES", 100)):
            with self.subTest(limit=limit), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                legacy = root / "games" / "agent" / "demo"
                legacy.mkdir(parents=True)
                (legacy / "index.html").write_bytes(b"game")
                (legacy / "index.wasm").write_bytes(b"\x00asm")
                destination = root / "sites" / "agent" / "demo"
                destination.parent.mkdir(parents=True)
                account = SimpleNamespace(pw_name="agent", pw_uid=os.getuid())
                stderr = io.StringIO()
                with (
                    patch.object(static_web_publish, "LEGACY_GAMES_ROOT", str(root / "games")),
                    patch.object(static_web_publish, "SITES_ROOT", str(root / "sites")),
                    patch.object(static_web_publish, "_current_account", return_value=account),
                    patch.object(static_web_publish, "_base_url", return_value="https://vm.test:8443"),
                    patch.object(static_publication, limit, value),
                    contextlib.redirect_stderr(stderr),
                ):
                    self.assertEqual(static_web_publish.migrate_legacy_sites(), [
                        "https://vm.test:8443/sites/agent/demo/",
                    ])
                    result = static_web_publish.verify_site(argparse.Namespace(
                        name="demo", project=None, output=None, local_only=True, timeout=60,
                    ))
                self.assertEqual(result["issue"], "receipt_missing")
                self.assertIn("No verification receipt for demo", stderr.getvalue())
                self.assertFalse(legacy.exists())
                self.assertEqual((destination / "index.html").read_bytes(), b"game")
                self.assertEqual((destination / "index.wasm").read_bytes(), b"\x00asm")
                self.assertEqual(static_web_publish.site_profile(str(destination)), "godot")

    def test_publishes_existing_output_atomically_and_updates_catalog(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            project = os.path.join(temporary_dir, "project")
            output = os.path.join(project, "dist")
            sites_root = os.path.join(temporary_dir, "sites")
            user_root = os.path.join(sites_root, "agent")
            os.makedirs(output)
            os.makedirs(user_root)
            with open(os.path.join(project, "package.json"), "w", encoding="utf-8") as file_obj:
                json.dump({"name": "demo-site"}, file_obj)
            with open(os.path.join(output, "index.html"), "w", encoding="utf-8") as file_obj:
                file_obj.write("new site")
            old_site = os.path.join(user_root, "demo")
            os.mkdir(old_site)
            with open(os.path.join(old_site, "index.html"), "w", encoding="utf-8") as file_obj:
                file_obj.write("old site")
            url_file = os.path.join(temporary_dir, "base-url")
            with open(url_file, "w", encoding="utf-8") as file_obj:
                file_obj.write("https://sites.example:8443\n")
            account = SimpleNamespace(pw_name="agent", pw_uid=os.getuid())

            with (
                patch.object(static_web_publish, "SITES_ROOT", sites_root),
                patch.object(static_web_publish, "BASE_URL_FILE", url_file),
                patch.object(static_web_publish, "_current_account", return_value=account),
            ):
                result = static_web_publish.publish(_args(project))

            self.assertTrue(result["ok"])
            self.select_node.assert_not_called()
            self.assertEqual(result["url"], "https://sites.example:8443/sites/agent/demo/")
            with open(os.path.join(old_site, "index.html"), encoding="utf-8") as file_obj:
                self.assertEqual(file_obj.read(), "new site")
            self.assertTrue(os.path.isfile(os.path.join(old_site, ".basaltwater.json")))
            receipt_path = Path(old_site) / static_publication.RECEIPT_FILE
            self.assertEqual(receipt_path.stat().st_mode & 0o777, 0o600)
            receipt = static_publication.read_receipt(old_site)
            self.assertEqual(receipt["source"], {"commit": "a" * 40, "dirty": False})
            self.assertFalse(receipt["build_performed"])
            self.assertEqual(set(receipt["artifacts"]), {"index.html"})
            self.assertNotIn("source", result["metadata"])
            with open(os.path.join(user_root, "index.html"), encoding="utf-8") as file_obj:
                self.assertIn("demo-site", file_obj.read())

    def test_build_installs_missing_dependencies_and_runs_package_script(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            project = os.path.join(temporary_dir, "project")
            output = os.path.join(project, "dist")
            os.makedirs(project)
            with open(os.path.join(project, "package.json"), "w", encoding="utf-8") as file_obj:
                json.dump({"name": "demo", "scripts": {"build": "vite build"}}, file_obj)
            with open(os.path.join(project, "package-lock.json"), "w", encoding="utf-8"):
                pass

            commands: list[list[str]] = []

            def run(command: list[str], **_kwargs: object) -> SimpleNamespace:
                commands.append(command)
                if command == ["npm", "run", "build"]:
                    os.mkdir(output)
                    with open(os.path.join(output, "index.html"), "w", encoding="utf-8"):
                        pass
                return SimpleNamespace(returncode=0)

            with patch.object(static_web_publish, "run", side_effect=run) as execute:
                static_web_publish._run_project_build(project, {"scripts": {"build": "vite"}}, install=True)

            self.assertEqual(commands, [["npm", "ci"], ["npm", "run", "build"]])
            self.select_node.assert_called_once_with(project)
            self.assertEqual([call.kwargs["env"] for call in execute.call_args_list],
                             [self.environment, self.environment])

    def test_rejects_symlinks_in_static_output(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            output = os.path.join(temporary_dir, "dist")
            os.mkdir(output)
            with open(os.path.join(output, "index.html"), "w", encoding="utf-8"):
                pass
            os.symlink("index.html", os.path.join(output, "linked.html"))

            with self.assertRaisesRegex(ValueError, "symlink"):
                static_web_publish._validate_output_tree(output)

    def test_json_publication_keeps_build_logs_on_stderr(self) -> None:
        for failure in (None, "runtime", "install", "build"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                project = Path(directory) / "project"
                output = project / "dist"
                output.mkdir(parents=True)
                (output / "index.html").write_text("new site", encoding="utf-8")
                (project / "package.json").write_text(
                    json.dumps({"scripts": {"build:web": "vite build"}}), encoding="utf-8",
                )
                sites_root = Path(directory) / "sites"
                destination = sites_root / "agent" / "demo"
                destination.mkdir(parents=True)
                (destination / "index.html").write_text("old site", encoding="utf-8")
                stdout, stderr = io.StringIO(), io.StringIO()
                self.select_node.side_effect = ValueError("Project Node unavailable") if failure == "runtime" else None

                def run(command: list[str], **kwargs: object) -> SimpleNamespace:
                    phase = "build" if command == ["npm", "run", "build:web"] else "install"
                    print(f"{phase} log", file=kwargs.get("stdout"))
                    return SimpleNamespace(returncode=1 if phase == failure else 0)

                with (
                    patch.object(static_web_publish, "SITES_ROOT", str(sites_root)),
                    patch.object(static_web_publish, "_base_url", return_value=None),
                    patch.object(static_web_publish, "_current_account", return_value=SimpleNamespace(pw_name="agent", pw_uid=os.getuid())),
                    patch.object(static_web_publish, "run", side_effect=run) as execute,
                    contextlib.redirect_stdout(stdout),
                    contextlib.redirect_stderr(stderr),
                ):
                    status = static_web_publish.main([
                        "demo", "--project", str(project), "--build-script", "build:web", "--json",
                    ])
                result = json.loads(stdout.getvalue())
                self.assertEqual(result["ok"], failure is None)
                self.assertEqual(status, 0 if failure is None else 2 if failure == "runtime" else 1)
                if failure == "runtime":
                    execute.assert_not_called()
                    self.assertIn("Project Node unavailable", result["error"])
                else:
                    self.assertIn("install log", stderr.getvalue())
                if failure in (None, "build"):
                    self.assertIn("build log", stderr.getvalue())
                self.assertEqual(
                    (destination / "index.html").read_text(encoding="utf-8"),
                    "new site" if failure is None else "old site",
                )

    def test_declared_package_manager_build_and_invalid_workflows(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            package = {"packageManager": "pnpm@10.0.0", "scripts": {"build:web": "vite build"}}
            with patch.object(static_web_publish, "run", return_value=SimpleNamespace(returncode=0)) as execute:
                static_web_publish._run_project_build(directory, package, script="build:web", install=True)
            self.assertEqual([call.args[0] for call in execute.call_args_list], [
                ["corepack", "pnpm", "install", "--no-frozen-lockfile"],
                ["corepack", "pnpm", "run", "build:web"],
            ])
            self.select_node.reset_mock()
            for problem in ("missing", "-build", "build\n", "conflict"):
                with self.subTest(problem=problem):
                    script = "build:web" if problem == "conflict" else problem
                    if problem == "conflict":
                        (Path(directory) / "package-lock.json").write_text('{}')
                    with patch.object(static_web_publish, "run") as execute:
                        with self.assertRaises(ValueError):
                            static_web_publish._run_project_build(directory, package, script=script, install=True)
                    execute.assert_not_called()
                    self.select_node.assert_not_called()

    def test_scan_failure_preserves_publication_before_copying(self) -> None:
        for unreadable_root in (False, True):
            with self.subTest(root=unreadable_root), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                project = root / "project"
                output = project / "dist"
                child = output / "unreadable"
                child.mkdir(parents=True)
                (output / "index.html").write_text("new site", encoding="utf-8")
                sites = root / "sites"
                destination = sites / "agent" / "demo"
                destination.mkdir(parents=True)
                (destination / "index.html").write_text("old site", encoding="utf-8")
                real_scandir = os.scandir
                failed_path = str(output if unreadable_root else child)

                def scan(path):
                    if os.fspath(path) == failed_path:
                        raise PermissionError(13, "Permission denied", failed_path)
                    return real_scandir(path)

                with (
                    patch.object(static_web_publish, "SITES_ROOT", str(sites)),
                    patch.object(static_web_publish, "_current_account", return_value=SimpleNamespace(pw_name="agent", pw_uid=os.getuid())),
                    patch.object(static_web_publish.os, "scandir", side_effect=scan),
                    patch.object(static_web_publish.shutil, "copytree") as copy,
                    patch.object(static_web_publish, "_replace_site") as activate,
                ):
                    with self.assertRaisesRegex(RuntimeError, "Could not validate static output"):
                        static_web_publish.publish(_args(str(project)))
                    copy.assert_not_called()
                    activate.assert_not_called()
                self.assertEqual((destination / "index.html").read_text(), "old site")

    def test_remove_requires_confirmation_and_owned_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            sites_root = os.path.join(temporary_dir, "sites")
            user_root = os.path.join(sites_root, "agent")
            site = os.path.join(user_root, "demo")
            os.makedirs(site)
            account = SimpleNamespace(pw_name="agent", pw_uid=os.getuid())
            with patch.object(static_web_publish, "SITES_ROOT", sites_root):
                with self.assertRaisesRegex(ValueError, "requires --yes"):
                    static_web_publish.remove_site(account, "demo", False)
                static_web_publish.remove_site(account, "demo", True)

            self.assertFalse(os.path.exists(site))

    def test_remove_acquires_publication_lock_before_inspecting_site(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "agent"
            root.mkdir()
            site = root / "demo"
            account = SimpleNamespace(pw_name="agent", pw_uid=os.getuid())

            def acquire(descriptor: int, operation: int) -> None:
                self.assertEqual(operation, static_web_publish.fcntl.LOCK_EX)
                self.assertEqual(
                    os.fstat(descriptor).st_ino,
                    (root / ".basaltwater-demo.lock").stat().st_ino,
                )
                # Model a publisher completing while removal waits for its lock.
                site.mkdir()

            with (
                patch.object(static_web_publish, "SITES_ROOT", directory),
                patch.object(static_web_publish.fcntl, "flock", side_effect=acquire) as lock,
                patch.object(static_web_publish, "write_user_catalog") as catalog,
            ):
                static_web_publish.remove_site(account, "demo", True)
                lock.assert_called_once()
                catalog.assert_called_once_with(str(root), "agent")
            self.assertFalse(site.exists())

    def test_verification_detects_stale_local_and_served_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "dist"
            output.mkdir()
            (output / "index.html").write_text("published", encoding="utf-8")
            static_publication.write_receipt(str(output), directory, output="dist", published_at="now", built=True)
            record = static_publication.read_receipt(str(output))["artifacts"]["index.html"]
            with patch.object(static_publication, "_served_hash", return_value=record) as fetch:
                result = static_publication.verify_receipt(str(output), url="https://vm.test/sites/agent/demo/", project=directory)
            self.assertTrue(result["ok"])
            self.assertTrue(result["source_matches"])
            self.assertFalse(result["rendering_verified"])
            self.assertEqual(result["served_artifacts_checked"], 1)
            self.assertEqual(fetch.call_args.args[0], "https://vm.test/sites/agent/demo/index.html")
            with patch.object(static_publication, "_served_hash", return_value={"size": 1, "sha256": "b" * 64}):
                result = static_publication.verify_receipt(str(output), url="https://vm.test/sites/agent/demo/")
            self.assertFalse(result["ok"])
            self.assertEqual(result["issues"][0]["component"], "served")
            (output / "index.html").write_text("changed locally", encoding="utf-8")
            result = static_publication.verify_receipt(str(output), url=None)
            self.assertEqual(result["issue"], "artifact_mismatch")
            self.assertEqual(result["issues"][0]["component"], "publication")

    def test_local_build_inventory_and_https_failure_are_distinct(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            publication = Path(directory) / "published"
            local = Path(directory) / "local"
            publication.mkdir()
            local.mkdir()
            (publication / "index.html").write_text("published", encoding="utf-8")
            (local / "index.html").write_text("new build", encoding="utf-8")
            static_publication.write_receipt(str(publication), directory, output="dist", published_at="now", built=True)
            result = static_publication.verify_receipt(str(publication), url=None, local_output=str(local))
            self.assertEqual(result["issues"][0]["component"], "local_build")
            for error in (TimeoutError("timed out"), static_publication.http.client.IncompleteRead(b"partial")):
                with self.subTest(error=type(error).__name__), patch.object(static_publication, "_served_hash", side_effect=error):
                    result = static_publication.verify_receipt(str(publication), url="https://vm.test/site/")
                self.assertEqual(result["issue"], "served_artifact_unavailable")
                self.assertFalse(result["ok"])

    def test_verification_deadline_keeps_completed_https_results(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            for name in ("index.html", "slow.js"):
                (Path(directory) / name).write_text("site")
            static_publication.write_receipt(directory, None, output=None, published_at="now", built=False)
            record = static_publication.read_receipt(directory)["artifacts"]["index.html"]

            def expire(_command, *, on_output, **_kwargs):
                on_output(json.dumps(record) + "\n")
                raise CommandTimeoutError("fixture", 1)

            self.https_worker.side_effect = expire
            result = static_publication.verify_receipt(directory, url="https://vm.test/site/", timeout=1)
            self.assertEqual(self.https_worker.call_args.kwargs["timeout"], 1)
            self.assertEqual(result["served_artifacts_checked"], 1)
            self.assertEqual(result["issue"], "served_artifact_unavailable")
            self.assertEqual(result["issues"][0]["path"], "slow.js")
            self.assertEqual(result["issues"][0]["error"], "Publication verification deadline reached")

    def test_site_verify_prefers_recorded_build_output_with_explicit_override(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "project"
            recorded = project / "web" / "dist"
            recorded.mkdir(parents=True)
            (recorded / "index.html").write_bytes(b"published")
            default = project / "dist"
            default.mkdir()
            (default / "index.html").write_bytes(b"unrelated")
            (root / "sites" / "agent").mkdir(parents=True)
            account = SimpleNamespace(pw_name="agent", pw_uid=os.getuid())
            with (
                patch.object(static_web_publish, "SITES_ROOT", str(root / "sites")),
                patch.object(static_web_publish, "_current_account", return_value=account),
                patch.object(static_web_publish, "_base_url", return_value=None),
            ):
                static_web_publish.publish(_args(str(project), output="web/dist"))
                args = argparse.Namespace(name="demo", project=str(project), output=None,
                                          local_only=True, timeout=60)
                self.assertTrue(static_web_publish.verify_site(args)["ok"])
                args.output = "dist"
                result = static_web_publish.verify_site(args)
                self.assertEqual([issue["component"] for issue in result["issues"]], ["local_build"])

    def test_verification_accepts_a_gateway_ipv6_address(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "index.html").write_bytes(b"site")
            static_publication.write_receipt(directory, None, output=None, published_at="now", built=False)
            record = static_publication.read_receipt(directory)["artifacts"]["index.html"]
            url = "https://[2001:db8::10]:8443/sites/agent/demo/"
            with patch.object(static_publication, "_served_hash", return_value=record) as fetch:
                result = static_publication.verify_receipt(directory, url=url)
            self.assertTrue(result["ok"])
            self.assertEqual(result["served_artifacts_checked"], 1)
            self.assertEqual(fetch.call_args.args[0], url + "index.html")

    def test_verification_checks_hidden_artifacts_on_disk_only(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            public = ("index.html", "assets/icon.svg")
            hidden = (".metadata", "assets/.cache/manifest.json", "assets/.marker")
            for name in (*public, *hidden):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(name, encoding="utf-8")
            static_publication.write_receipt(directory, None, output=None, published_at="now", built=False)
            receipt = static_publication.read_receipt(directory)
            url = "https://vm.test/sites/agent/demo/"
            served = {url + name: receipt["artifacts"][name] for name in public}

            def fetch_artifact(artifact_url, _size, _deadline, *, opener):
                if artifact_url not in served:
                    raise PermissionError("Hidden artifact is blocked by the gateway")
                return served[artifact_url]

            with patch.object(static_publication, "_served_hash", side_effect=fetch_artifact) as fetch:
                result = static_publication.verify_receipt(directory, url=url)
            self.assertTrue(result["ok"], result["issues"])
            self.assertEqual(result["artifacts"], 5)
            self.assertEqual(result["hidden_artifacts"], 3)
            self.assertEqual(result["served_artifacts_checked"], 2)
            self.assertCountEqual([call.args[0] for call in fetch.call_args_list], served)

            (root / hidden[1]).write_text("changed", encoding="utf-8")
            result = static_publication.verify_receipt(directory, url=None)
            self.assertEqual(result["issue"], "artifact_mismatch")
            self.assertEqual(result["issues"][0]["component"], "publication")

    def test_served_hashes_share_tls_context_and_read_bounded_identity_bytes(self) -> None:
        responses = [io.BytesIO(b"site"), io.BytesIO(b"script")]
        for response in responses:
            response.status = 200
            response.headers = {}
        opener = Mock()
        opener.open.side_effect = responses
        with (
            patch.object(static_publication.urllib.request, "build_opener", return_value=opener) as build_opener,
            patch.object(static_publication.ssl, "create_default_context") as tls,
            patch.object(static_publication.time, "monotonic", return_value=10),
        ):
            records = list(static_publication._served_hashes(
                "https://vm.test/", [("index.html", 4), ("a script.js", 6)], 20,
            ))
        self.assertEqual(records, [{"size": len(body), "sha256": hashlib.sha256(body).hexdigest()}
                                  for body in (b"site", b"script")])
        build_opener.assert_called_once()
        tls.assert_called_once_with()
        self.assertEqual([call.args[0].full_url for call in opener.open.call_args_list],
                         ["https://vm.test/index.html", "https://vm.test/a%20script.js"])
        for call in opener.open.call_args_list:
            self.assertEqual(call.args[0].get_header("Accept-encoding"), "identity")
            self.assertEqual(call.kwargs["timeout"], 10)

    def test_receipt_failure_does_not_activate_an_unverified_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "project" / "dist"
            output.mkdir(parents=True)
            (output / "index.html").write_text("new", encoding="utf-8")
            sites = Path(directory) / "sites"
            old = sites / "agent" / "demo"
            old.mkdir(parents=True)
            (old / "index.html").write_text("old", encoding="utf-8")
            with (
                patch.object(static_web_publish, "SITES_ROOT", str(sites)),
                patch.object(static_web_publish, "_current_account", return_value=SimpleNamespace(pw_name="agent", pw_uid=os.getuid())),
                patch.object(static_web_publish, "write_receipt", side_effect=OSError("receipt failed")),
                patch.object(static_web_publish, "_base_url", return_value=None),
            ):
                with self.assertRaisesRegex(OSError, "receipt failed"):
                    static_web_publish.publish(_args(str(output.parent)))
            self.assertEqual((old / "index.html").read_text(), "old")

    def test_oversized_receipt_preserves_the_previous_site(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "project" / "dist"
            output.mkdir(parents=True)
            (output / "index.html").write_text("new", encoding="utf-8")
            sites = Path(directory) / "sites"
            old = sites / "agent" / "demo"
            old.mkdir(parents=True)
            (old / "index.html").write_text("old", encoding="utf-8")
            static_publication.write_receipt(str(old), directory, output="dist", published_at="before", built=False)
            previous = (old / static_publication.RECEIPT_FILE).read_bytes()
            with (
                patch.object(static_web_publish, "SITES_ROOT", str(sites)),
                patch.object(static_web_publish, "_current_account", return_value=SimpleNamespace(pw_name="agent", pw_uid=os.getuid())),
                patch.object(static_web_publish, "_base_url", return_value=None),
                patch.object(static_publication, "MAX_RECEIPT_BYTES", 100),
            ):
                with self.assertRaisesRegex(ValueError, "receipt exceeds"):
                    static_web_publish.publish(_args(str(output.parent)))
            self.assertEqual((old / "index.html").read_text(), "old")
            self.assertEqual((old / static_publication.RECEIPT_FILE).read_bytes(), previous)
            self.assertTrue(static_publication.verify_receipt(str(old), url=None)["ok"])

    def test_verification_distinguishes_source_changes_and_unknown_dirty_provenance(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "index.html").write_text("site", encoding="utf-8")
            static_publication.write_receipt(directory, directory, output="dist", published_at="now", built=False)
            for source, ok, matches, warnings in (
                ({"commit": "b" * 40, "dirty": False}, False, False, []),
                ({"commit": "a" * 40, "dirty": True}, True, None, ["dirty_source_provenance_unverified"]),
                ({"commit": None, "dirty": None}, True, None, ["source_revision_unavailable"]),
            ):
                with self.subTest(source=source), patch.object(static_publication, "source_state", return_value=source):
                    result = static_publication.verify_receipt(directory, url=None, project=directory)
                self.assertEqual((result["ok"], result["source_matches"], result["warnings"]), (ok, matches, warnings))

    def test_verification_refuses_unsafe_receipt_paths_and_public_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "index.html").write_text("site", encoding="utf-8")
            static_publication.write_receipt(directory, directory, output="dist", published_at="now", built=False)
            path = Path(directory) / static_publication.RECEIPT_FILE
            receipt = json.loads(path.read_text())
            for unsafe in ("..", "../secret", "/secret", "assets/../secret"):
                modified = {**receipt, "artifacts": {**receipt["artifacts"], unsafe: receipt["artifacts"]["index.html"]}}
                path.write_text(json.dumps(modified), encoding="utf-8")
                with self.subTest(unsafe=unsafe), self.assertRaises(ValueError):
                    static_publication.read_receipt(directory)
                path.write_text(json.dumps({**receipt, "output": unsafe}), encoding="utf-8")
                with self.subTest(output=unsafe), self.assertRaisesRegex(ValueError, "Unsafe publication output"):
                    static_publication.read_receipt(directory)
            path.write_text(json.dumps(receipt), encoding="utf-8")
            path.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "private"):
                static_publication.read_receipt(directory)

    def test_verify_command_missing_receipt_is_json_and_never_publishes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            sites = Path(directory) / "agent" / "legacy"
            sites.mkdir(parents=True)
            (sites / "index.html").write_text("legacy site", encoding="utf-8")
            stdout = io.StringIO()
            with (
                patch.object(static_web_publish, "SITES_ROOT", directory),
                patch.object(static_web_publish, "_current_account", return_value=SimpleNamespace(pw_name="agent", pw_uid=os.getuid())),
                patch.object(static_web_publish, "publish") as publish,
                contextlib.redirect_stdout(stdout),
            ):
                code = basaltwater_web.main(["site", "verify", "legacy", "--local-only", "--json"])
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(stdout.getvalue())["issue"], "receipt_missing")
            publish.assert_not_called()

    def test_site_lock_rejects_links_and_special_files_without_chmod(self) -> None:
        for kind in ("symlink", "hardlink", "fifo"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                outside = root / "outside"
                outside.write_text("preserve", encoding="utf-8")
                outside.chmod(0o644)
                lock_path = root / ".basaltwater-demo.lock"
                if kind == "symlink":
                    lock_path.symlink_to(outside)
                elif kind == "hardlink":
                    os.link(outside, lock_path)
                else:
                    os.mkfifo(lock_path)
                with self.assertRaises((OSError, RuntimeError)):
                    with static_web_publish._site_lock(directory, "demo"):
                        self.fail("Unsafe lock was accepted")
                self.assertEqual(outside.read_text(encoding="utf-8"), "preserve")
                self.assertEqual(outside.stat().st_mode & 0o777, 0o644)

    def test_receipt_records_private_provenance_for_site_status_and_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "project"
            output = project / "dist" / "site"
            output.mkdir(parents=True)
            (project / "package.json").write_text(json.dumps({
                "name": "demo", "scripts": {"build:web": "vite build"},
            }), encoding="utf-8")
            (output / "index.html").write_text("v1", encoding="utf-8")
            sites = root / "sites"
            (sites / "agent").mkdir(parents=True)
            destination = sites / "agent" / "demo"
            url = "https://vm.test:8443/sites/agent/demo/"
            account = SimpleNamespace(pw_name="agent", pw_uid=os.getuid())
            built_scripts: list[str] = []

            def fake_build(project_dir, _package, *, install, json_output, timeout, script):
                self.assertEqual(project_dir, str(project.resolve()))
                self.assertFalse(install)
                built_scripts.append(script)
                (output / "index.html").write_text(f"built-{len(built_scripts)}", encoding="utf-8")

            def served_hash(artifact_url, _size, _deadline, *, opener):
                self.assertTrue(artifact_url.startswith(url))
                return static_publication._hash_file(str(destination / artifact_url.removeprefix(url)))

            def run_cli(*argv: str) -> tuple[int, dict[str, object]]:
                with contextlib.redirect_stdout(stream := io.StringIO()):
                    code = basaltwater_web.main([*argv, "--json"])
                return code, json.loads(stream.getvalue())

            with (
                patch.object(static_web_publish, "SITES_ROOT", str(sites)),
                patch.object(static_web_publish, "_current_account", return_value=account),
                patch.object(static_web_publish, "_base_url", return_value="https://vm.test:8443"),
                patch.object(static_web_publish, "_run_project_build", side_effect=fake_build),
                patch.object(static_publication, "_served_hash", side_effect=served_hash),
                patch.object(basaltwater_web, "_load_policy", return_value={"access_sources": ["192.0.2.0/24"]}),
            ):
                code, published = run_cli(
                    "publish", "site", "demo", "--project", str(project),
                    "--build-script", "build:web", "--output", "dist/site", "--no-install",
                )
                self.assertEqual(code, 0)
                self.assertTrue(published["ok"])
                self.assertNotIn("project", published["metadata"])
                public_meta = json.loads((destination / static_web_publish.METADATA_FILE).read_text(encoding="utf-8"))
                self.assertNotIn("project", public_meta)
                receipt = static_publication.read_receipt(str(destination))
                self.assertEqual(receipt["project"], str(project.resolve()))
                self.assertEqual(receipt["publish"], {
                    "profile": "static",
                    "no_build": False,
                    "output": "dist/site",
                    "build_script": "build:web",
                    "no_install": True,
                })

                code, status_current = run_cli("site", "status", "demo")
                self.assertEqual(code, 0)
                self.assertFalse(status_current["stale"])
                self.assertTrue(status_current["refresh_ready"])
                self.assertEqual(status_current["client_url"], url)
                self.assertEqual(status_current["refresh_argv"], ["basaltwater-web", "site", "refresh", "demo", "--json"])

                with patch.object(static_web_publish, "source_state", return_value={"commit": "b" * 40, "dirty": False}):
                    code, status_stale = run_cli("site", "status", "demo")
                self.assertEqual(code, 0)
                self.assertTrue(status_stale["stale"])
                self.assertFalse(status_stale["commit_matches"])
                self.assertIn("site refresh demo", status_stale["remediation"])

                with (
                    patch.object(static_web_publish, "source_state", return_value={"commit": "b" * 40, "dirty": False}),
                    patch.object(static_publication, "source_state", return_value={"commit": "b" * 40, "dirty": False}),
                ):
                    code, refreshed = run_cli("site", "refresh", "demo")
                self.assertEqual(code, 0)
                self.assertTrue(refreshed["ok"])
                self.assertTrue(refreshed["refreshed"])
                self.assertTrue(refreshed["verification"]["ok"])
                self.assertEqual(refreshed["verification"]["source"]["commit"], "b" * 40)
                self.assertEqual(built_scripts, ["build:web", "build:web"])
                self.assertEqual((destination / "index.html").read_text(encoding="utf-8"), "built-2")

    def test_site_refresh_preflight_failures_report_no_effect(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sites = root / "sites"
            user_root = sites / "agent"
            user_root.mkdir(parents=True)
            account = SimpleNamespace(pw_name="agent", pw_uid=os.getuid())

            # 1. Missing receipt
            no_receipt = user_root / "no-receipt"
            no_receipt.mkdir()
            (no_receipt / "index.html").write_text("old", encoding="utf-8")

            # 2. Legacy receipt without project/publish metadata
            legacy = user_root / "legacy"
            legacy.mkdir()
            (legacy / "index.html").write_text("legacy", encoding="utf-8")
            static_publication.write_receipt(str(legacy), None, output="dist", published_at="now", built=False)

            # 3. Recorded project no longer exists
            gone_site = user_root / "gone"
            gone_site.mkdir()
            (gone_site / "index.html").write_text("gone", encoding="utf-8")
            missing_project = root / "deleted-project"
            static_publication.write_receipt(
                str(gone_site), str(missing_project), output="dist", published_at="now", built=False,
                publish={"profile": "static", "no_build": True, "output": "dist", "build_script": None, "no_install": False},
            )

            with (
                patch.object(static_web_publish, "SITES_ROOT", str(sites)),
                patch.object(static_web_publish, "_current_account", return_value=account),
                patch.object(static_web_publish, "publish") as publish_mock,
            ):
                for name, expected_issue in (
                    ("missing", "site_not_found"),
                    ("no-receipt", "receipt_missing"),
                    ("legacy", "refresh_metadata_missing"),
                    ("gone", "project_unavailable"),
                ):
                    with self.subTest(name=name), contextlib.redirect_stdout(stream := io.StringIO()):
                        code = basaltwater_web.main(["site", "refresh", name, "--json"])
                    self.assertEqual(code, 1)
                    payload = json.loads(stream.getvalue())
                    self.assertFalse(payload["ok"])
                    self.assertEqual(payload["issue"], expected_issue)
                    self.assertEqual(payload["stage"], "preflight")
                    self.assertEqual(payload["effect"], "none")
                publish_mock.assert_not_called()

    def test_receipt_rejects_unsafe_project_and_publish_settings(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "index.html").write_text("site", encoding="utf-8")
            static_publication.write_receipt(directory, directory, output="dist", published_at="now", built=False)
            path = Path(directory) / static_publication.RECEIPT_FILE
            base = json.loads(path.read_text(encoding="utf-8"))
            for bad in (
                {"project": "relative/path"},
                {"project": "/tmp/../escape"},
                {"publish": {"profile": "unknown", "no_build": False, "output": "dist"}},
                {"publish": {"profile": "static", "no_build": True, "output": "dist", "build_script": "build", "no_install": False}},
                {"publish": {"profile": "godot", "no_build": True, "output": "web", "preset": "Web", "debug": False, "no_precompress": False}},
                {"publish": {"profile": "static", "no_build": False, "output": "../out", "build_script": None, "no_install": False}},
            ):
                path.write_text(json.dumps({**base, **bad}), encoding="utf-8")
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    static_publication.read_receipt(directory)

    def test_site_link_records_provenance_without_touching_served_files_and_enables_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "app"
            output = project / "dist" / "site"
            output.mkdir(parents=True)
            (project / "package.json").write_text(json.dumps({
                "name": "app", "scripts": {"build:web": "vite build"},
            }), encoding="utf-8")
            (output / "index.html").write_text("fresh", encoding="utf-8")
            sites = root / "sites"
            user_root = sites / "agent"
            legacy = user_root / "app-site"
            legacy.mkdir(parents=True)
            (legacy / "index.html").write_text("existing-served", encoding="utf-8")
            static_publication.write_receipt(
                str(legacy), None, output="dist/site", published_at="2026-01-01T00:00:00Z", built=True,
            )
            no_receipt = user_root / "bare"
            no_receipt.mkdir()
            (no_receipt / "index.html").write_text("bare", encoding="utf-8")
            account = SimpleNamespace(pw_name="agent", pw_uid=os.getuid())

            def run_cli(*argv: str) -> tuple[int, dict[str, object]]:
                with contextlib.redirect_stdout(stream := io.StringIO()):
                    code = basaltwater_web.main([*argv, "--json"])
                return code, json.loads(stream.getvalue())

            with (
                patch.object(static_web_publish, "SITES_ROOT", str(sites)),
                patch.object(static_web_publish, "_current_account", return_value=account),
                patch.object(static_web_publish, "_base_url", return_value="https://vm.test:8443"),
                patch.object(basaltwater_web, "_load_policy", return_value={"access_sources": ["192.0.2.0/24"]}),
            ):
                # Preflight refuses missing site and missing receipt with effect=none.
                for name, expected_issue in (("missing", "site_not_found"), ("bare", "receipt_missing")):
                    code, err = run_cli("site", "link", name, "--project", str(project))
                    self.assertEqual(code, 1)
                    self.assertEqual(err["issue"], expected_issue)
                    self.assertEqual(err["stage"], "preflight")
                    self.assertEqual(err["effect"], "none")

                # Missing script in package.json is rejected before touching receipt.
                code, bad_script = run_cli(
                    "site", "link", "app-site", "--project", str(project), "--build-script", "missing",
                )
                self.assertEqual(code, 2)
                self.assertEqual(bad_script["issue"], "invalid_input")
                self.assertNotIn("project", static_publication.read_receipt(str(legacy)))

                # Valid link updates only receipt provenance, preserving served bytes and original receipt fields.
                code, linked = run_cli(
                    "site", "link", "app-site", "--project", str(project), "--build-script", "build:web",
                )
                self.assertEqual(code, 0)
                self.assertTrue(linked["ok"])
                self.assertTrue(linked["refresh_ready"])
                self.assertEqual(linked["project"], str(project.resolve()))
                self.assertEqual(linked["publish"], {
                    "profile": "static",
                    "no_build": False,
                    "output": "dist/site",
                    "build_script": "build:web",
                    "no_install": False,
                })
                self.assertEqual((legacy / "index.html").read_text(encoding="utf-8"), "existing-served")
                receipt = static_publication.read_receipt(str(legacy))
                self.assertEqual(receipt["published_at"], "2026-01-01T00:00:00Z")
                self.assertEqual(receipt["artifacts"]["index.html"]["size"], len("existing-served"))

                listed = static_web_publish.list_sites(account)
                app_row = next(row for row in listed if row["site"] == "app-site")
                self.assertEqual(app_row["project_name"], "app")
                self.assertTrue(app_row["refresh_ready"])

                code, status = run_cli("site", "status", "app-site")
                self.assertEqual(code, 0)
                self.assertTrue(status["refresh_ready"])
                self.assertEqual(status["project"], str(project.resolve()))


if __name__ == "__main__":
    unittest.main()
