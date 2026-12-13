"""Exercise local adoption from inferred CI through review of release assets."""

from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from lib.manifest_init import add_project_manifest_subparser, run_project_manifest_command


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.manifest = self.root / "basaltwater.json"
        self.plan = self.root / ".basaltwater" / "publishing.json"
        self.parser = argparse.ArgumentParser()
        add_project_manifest_subparser(self.parser.add_subparsers())
        self.init_args = ("init-publishing", "--itch", "https://studio.itch.io/fable",
                          "--testing-itch", "studio/playtest", "--channel", "web=fable-{version}.zip")

    def command(self, command, *options, code=0):
        args = self.parser.parse_args(["manifest", command, str(self.root), *options, "--json"])
        with redirect_stdout(StringIO()) as stdout, redirect_stderr(StringIO()) as stderr:
            status = run_project_manifest_command(args)
        self.stderr = stderr.getvalue()
        result = json.loads(stdout.getvalue())
        self.assertEqual(status, code, result)
        self.assertEqual(result["ok"], code == 0)
        self.assertEqual(result["schema_version"], 1)
        return result

    def write_ci(self):
        self.manifest.write_text(json.dumps({"version": 1, "components": [], "ci": {
            "test": [{"argv": ["test-tool", "one;two", "$HOME"], "directory": "app", "env": {"MODE": "internal"}}],
            "build": [{"argv": ["build-tool"]}], "install": [{"argv": ["install-tool"]}]}}))

    def write_plan(self, plan):
        self.plan.parent.mkdir(exist_ok=True)
        self.plan.write_text(json.dumps(plan))

    def test_make_detection_never_executes_targets_or_selects_publish(self):
        makefile = self.root / "Makefile"
        makefile.write_text("release: build\n\t$(shell touch sentinel)\ninstall:\ncheck:=invalid\n\ttest:\n")
        with patch("subprocess.Popen", side_effect=AssertionError("executed code")):
            self.command("init", "--dry-run", code=2)
            makefile.write_text("build:\ntest:\ncheck:\n")
            proposal = self.command("init", "--dry-run")
            self.assertEqual(proposal["kind"], "make")
            self.assertEqual(proposal["manifest"], {"version": 1, "components": [], "ci": {
                "build": [{"argv": ["make", "build"]}], "test": [{"argv": ["make", "check"]}]}})
            self.assertFalse(self.manifest.exists())
            (self.root / "GNUmakefile").write_text("build:\nci:\ncheck-ci: build\n")
            (self.root / "index.html").touch()
            self.assertEqual(self.command("init", "--dry-run")["kind"], "static")
            result = self.command("init", "--kind", "make")
            self.assertEqual(result["manifest"]["ci"], {"test": [{"argv": ["make", "check-ci"]}]})
            self.assertEqual(self.command("check")["ci_stages"], {"test": 1})
        self.assertFalse((self.root / "sentinel").exists())

    def test_godot_export_preset_is_literal_and_unambiguous(self):
        (self.root / "project.godot").touch()
        presets = self.root / "export_presets.cfg"
        with patch("subprocess.Popen", side_effect=AssertionError("executed code")):
            self.command("init", "--kind", "godot-web", code=2)
            config = ('[preset.0]\nname="Linux"\nplatform="Linux"\n'
                      '[preset.0.options]\nplatform="Web"\n'
                      '[preset.1]\nname="Browser Release"\nplatform="Web"\n')
            presets.write_text(config)
            proposal = self.command("init", "--dry-run")
            self.assertEqual(proposal["kind"], "godot-web")
            manifest = proposal["manifest"]
            self.assertEqual(manifest["ci"]["build"][-1]["argv"][-3:],
                             ["--export-release", "Browser Release", "exports/web/index.html"])
            self.assertIn("'Browser Release'", manifest["components"][0]["build"][-1])
            self.assertEqual(manifest["components"][0]["output"], "exports/web")
            presets.write_text(config + '[preset.2]\nname="Other"\nplatform="Web"\n')
            self.command("init", code=2)
            self.assertFalse(self.manifest.exists())

    def test_make_rejects_special_files(self):
        path = self.root / "Makefile"
        os.mkfifo(path)
        self.command("init", code=2)
        path.unlink()
        path.symlink_to("missing")
        self.command("init", code=1)
        self.assertFalse(self.manifest.exists())

    def test_offline_build_report_and_no_deploy_fallback(self):
        (self.root / "index.html").touch()
        self.command("init")
        with patch("lib.manifest_workflows.run_streamed") as run:
            result = self.command("check")
            self.assertEqual(result["components"][0]["artifacts"], ["."])
            self.assertEqual(result["ci_stages"], {})
            self.command("ci", code=2)
            run.assert_not_called()

    def test_check_distinguishes_local_programs_from_worker_runtimes(self):
        self.write_ci()
        (self.root / "requirements.txt").touch()
        with patch("lib.manifest_workflows.shutil.which", return_value=None):
            report = self.command("check")
        self.assertEqual(report["build_runtimes"], ["python"])
        self.assertEqual(report["ci_programs"], ["build-tool", "install-tool", "test-tool"])
        self.assertIn("Missing from the current PATH", str(report["guidance"]))
        self.assertIn("ci.test needs app", str(report["guidance"]))

    def test_ci_preview_and_selection(self):
        self.write_ci()
        with patch("lib.manifest_workflows.run_streamed") as run:
            result = self.command("ci", "--dry-run")
            self.assertEqual([s["stage"] for s in result["steps"]], ["install", "build", "test"])
            self.assertEqual(result["steps"][-1]["env_names"], ["MODE"])
            self.assertNotIn("internal", str(result))
            self.command("ci", "--timeout", "0", code=2)
            run.assert_not_called()
            (self.root / "app").mkdir()
            run.return_value = 0
            self.assertEqual(self.command("ci", "--stage", "test")["completed_steps"], 1)
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0], ["test-tool", "one;two", "$HOME"])
            self.assertEqual(run.call_args.kwargs["cwd"], str(self.root / "app"))
            self.assertEqual(run.call_args.kwargs["env"]["MODE"], "internal")
            self.assertNotIn("internal", self.stderr)

    def test_ci_streams_to_stderr_and_stops_on_failure(self):
        self.write_ci()

        def execute(argv, **kwargs):
            kwargs["on_output"]("child output\n")
            return 3 if argv == ["build-tool"] else 0

        with patch("lib.manifest_workflows.run_streamed", side_effect=execute) as run:
            result = self.command("ci", code=1)
        self.assertIn("child output", self.stderr)
        self.assertEqual(run.call_count, 2)
        self.assertEqual((result["stage"], result["exit_code"], result["completed_steps"]), ("build", 3, 1))

    def test_ci_single_deadline_and_launch_errors(self):
        self.write_ci()
        with patch("lib.manifest_workflows.run_streamed", return_value=0) as run:
            with patch("lib.manifest_workflows.time.monotonic", side_effect=[0, 1, 10]):
                result = self.command("ci", "--timeout", "10", code=124)
            self.assertEqual(result["issue"], "wait_timeout")
            self.assertEqual(run.call_args.kwargs["timeout"], 9)
            run.side_effect = TimeoutError("private arguments")
            self.assertNotIn("private", str(self.command("ci", code=124)))
            run.side_effect = FileNotFoundError("missing tool")
            self.assertEqual(self.command("ci", code=1)["stage"], "install")

    def test_ci_rechecks_generated_directories_and_refuses_links(self):
        self.write_ci()
        with patch("lib.manifest_workflows.run_streamed", return_value=0) as run:
            self.assertEqual(self.command("ci", code=1)["completed_steps"], 2)
            (self.root / "app").symlink_to(self.root.parent)
            self.assertEqual(self.command("ci", code=2)["effect"], "none")
            self.assertEqual(run.call_count, 2)

    def test_check_rejects_oversized_combined_worker_workflow(self):
        self.manifest.write_text(json.dumps({"version": 1, "components": [], "ci": {
            "build": [{"argv": ["a"]}] * 100, "test": [{"argv": ["b"]}]}}))
        self.command("validate")
        self.assertIn("100 commands", self.command("check", code=2)["error"])

    def test_plan_preview_creation_and_preservation(self):
        preview = self.command(*self.init_args, "--dry-run")
        self.assertFalse(self.plan.parent.exists())
        result = self.command(*self.init_args)
        self.assertEqual(preview["publishing_plan"], result["publishing_plan"])
        self.assertEqual(json.loads(self.plan.read_text()), result["publishing_plan"])
        self.assertEqual(result["publishing_plan"]["itch"]["game"], "studio/fable")
        self.assertFalse(self.manifest.exists())
        self.command(*self.init_args, "--channel", "linux=b.tar.gz", code=2)
        self.assertEqual(json.loads(self.plan.read_text()), result["publishing_plan"])
        self.assertEqual(list(self.plan.parent.iterdir()), [self.plan])

    def test_unsafe_or_invalid_plan_never_written(self):
        for entry in ("web=second.zip", "windows=../fable.zip", "html5=second.zip", "noequals"):
            self.command(*self.init_args, "--channel", entry, code=2)
        self.assertFalse(self.plan.parent.exists())
        self.plan.parent.symlink_to(self.root)
        self.command(*self.init_args, code=2)
        self.command("check", code=2)
        self.assertFalse(self.plan.exists())

    def test_malformed_plan_fields(self):
        plan = self.command(*self.init_args, "--dry-run")["publishing_plan"]
        self.write_plan({**plan, "itch": {**plan["itch"], "testing_game": "", "demo_game": ""}})
        self.assertEqual(len(self.command("check")["release_assets"]), 1)
        for key, value in (("testing_game", 0), ("game", []), ("channels", {"web": 1})):
            self.write_plan({**plan, "itch": {**plan["itch"], key: value}})
            self.command("check", code=2)
        self.plan.write_text('{"version": 2, "version": 1}')
        self.command("check", code=2)
        self.plan.unlink()
        os.mkfifo(self.plan)
        self.command("check", code=2)

    def test_both_tracks_and_resolved_filenames_without_root_manifest(self):
        self.command(*self.init_args, "--channel", "linux=linux-{tag}.tar.gz")
        assets = self.root / "out"
        assets.mkdir()
        args = ("check", "--tag", "v1.2", "--assets-dir", "out")
        result = self.command(*args, code=2)
        self.assertFalse(result["manifest"])
        self.assertEqual(result["error"].count("missing"), 2)
        web = assets / "fable-1.2.zip"
        web.touch()
        linux = assets / "linux-v1.2.tar.gz"
        linux.symlink_to(self.plan)
        result = self.command(*args, code=2)
        self.assertIn("not a regular file", result["error"])
        self.assertIn("empty", result["error"])
        linux.unlink()
        linux.write_bytes(b"archive")
        with zipfile.ZipFile(web, "w") as archive:
            archive.writestr("index.html", "fixture")
        rows = self.command(*args)["release_assets"]
        self.assertEqual({r["destination"] for r in rows if r["browser"]}, {"studio/fable:web", "studio/playtest:web"})
        self.assertEqual({r["status"] for r in rows}, {"present"})
        self.assertEqual({r["track"] for r in rows}, {"Testing", "Default"})

    def test_zip_layout_and_browser_entrypoint_are_checked_without_extraction(self):
        plan = self.command(*self.init_args)["publishing_plan"]
        web = self.root / "fable-1.zip"
        args = ("check", "--tag", "v1", "--assets-dir", ".")
        web.write_bytes(b"broken")
        self.assertIn("invalid ZIP", self.command(*args, code=2)["error"])
        for member, hint in (("app/.env", "invalid ZIP"), ("Index.html", "lowercase"), ("app/index.html", "unwrap")):
            with zipfile.ZipFile(web, "w") as archive:
                archive.writestr(member, "fixture")
            self.assertIn(hint, self.command(*args, code=2)["error"])
        plan["builds"]["web"]["unwrap"] = True
        self.write_plan(plan)
        self.command(*args)
        self.assertFalse((self.root / "app").exists())
        with zipfile.ZipFile(web, "a") as archive:
            archive.writestr("other.txt", "fixture")
        self.assertIn("single outer directory", self.command(*args, code=2)["error"])

    def test_asset_directory_requires_plan_tag_and_local_directory(self):
        self.write_ci()
        self.command("check", "--tag", "v1", code=2)
        self.command(*self.init_args)
        self.command("check", "--assets-dir", ".", code=2)
        self.command("check", "--tag", "../v1", code=2)
        for path in ("../out", str(self.root)):
            self.command("check", "--tag", "v1", "--assets-dir", path, code=2)
        (self.root / "out").symlink_to(self.root)
        self.command("check", "--tag", "v1", "--assets-dir", "out", code=2)

    def test_steam_depots_and_testing_coverage(self):
        plan = self.command(*self.init_args, "--dry-run")["publishing_plan"]
        plan["builds"]["linux"] = {"archive": "linux-{tag}.zip"}
        steam = {"app": "1000", "depots": {"1001": "linux"}}
        plan["steam"] = {"full": steam}
        self.write_plan(plan)
        self.assertIn("Steam depot 1001", self.command("check", code=2)["error"])
        steam["testing_branch"] = "beta"
        self.write_plan(plan)
        rows = self.command("check", "--tag", "v1")["release_assets"]
        self.assertEqual(len(rows), 4)
        self.assertIn("Steam App 1000 · beta · Depot 1001", [r["destination"] for r in rows])
        steam.update(version_branch="v{major}.{minor}.x", stable_line="1.10")
        self.write_plan(plan)
        result = self.command("check", "--tag", "v1.10.12")
        self.assertEqual([row["version_branch"] for row in result["release_assets"] if "version_branch" in row], ["v1.10.x"])
        self.assertIn("limited to 1.10.x", self.command("check", "--tag", "1.1.0", code=2)["error"])

    def test_advanced_plan_comparison_uses_expanded_names(self):
        self.write_plan({"version": 1, "tracks": [
            {"name": "Default", "itch": [{"target": "studio/main:web", "archive": "{tag}.zip"}]},
            {"name": "Testing", "itch": [{"target": "studio/test:web", "archive": "v{version}.zip"}]}]})
        self.command("check")
        self.command("check", "--tag", "v1")
        self.assertIn("Testing does not cover", self.command("check", "--tag", "1", code=2)["error"])
