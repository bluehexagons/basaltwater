"""Exercise local adoption from inferred CI through review of release assets."""

from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
import gzip
import hashlib
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import tarfile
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

    def test_project_check_gives_runnable_commands_before_a_site_exists(self):
        self.manifest.write_text(json.dumps({"version": 1, "components": [
            {"name": "guide", "type": "static", "domain": "example.com", "path": "/help",
             "output": "public", "spa": True},
            {"name": "backend", "type": "service", "domain": "example.com", "path": "/api",
             "binary": "server", "port": "auto"}]}))
        report = self.command("check")
        site, backend = report["components"]
        self.assertEqual((site["output"], site["mount"], site["spa"]), ("public", "/help", True))
        self.assertNotIn("check_output_argv", backend)
        self.assertNotIn("rehearse_argv", backend)
        selector = [str(self.root.resolve()), "--component", "guide"]
        self.assertEqual(site["rehearse_argv"], ["basaltw", "manifest", "rehearse", *selector, "--json"])
        self.assertEqual(site["check_output_argv"],
                         ["basaltw", "manifest", "check-output", *selector, "--require-complete", "--json"])
        (self.root / "public").mkdir()
        (self.root / "public/index.html").write_text("<h1>Ready</h1>")
        with redirect_stdout(StringIO()) as stdout:
            code = run_project_manifest_command(self.parser.parse_args(site["check_output_argv"][1:]))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout.getvalue())["mount"], "/help/")

    def test_check_reports_listeners_that_limit_a_host_to_one_deployment(self):
        component = {"name": "server", "type": "service", "domain": "{{domain}}", "port": "auto",
                     "binary": "server", "build": "make server", "runtime_env": {"UDP_PORT": "3478"},
                     "public_udp": [{"port": 3478}]}
        self.manifest.write_text(json.dumps({"version": 1, "components": [component]}))
        report = self.command("check")
        self.assertEqual(report["components"][0]["public_udp"], [3478])
        self.assertIn("Only one deployment of this project can run per host", str(report["guidance"]))
        self.assertIn("{{udp_3478}}", str(report["guidance"]))

        component["runtime_env"]["UDP_PORT"] = "{{udp_3478}}"
        self.manifest.write_text(json.dumps({"version": 1, "components": [component]}))
        report = self.command("check")
        self.assertEqual(report["components"][0]["public_udp"], [3478])
        self.assertNotIn("Only one deployment", str(report["guidance"]))
        with redirect_stdout(StringIO()) as output:
            run_project_manifest_command(self.parser.parse_args(["manifest", "check", str(self.root)]))
        self.assertIn("public UDP 3478", output.getvalue())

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
            result = self.command("ci", "--stage", "test")
            self.assertEqual(result["completed_steps"], 1)
            self.assertEqual(result["step_results"][0]["status"], "passed")
            self.assertNotIn("internal", str(result))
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
        self.assertNotIn("child output", str(result))
        self.assertEqual([(r["stage"], r["status"], r["exit_code"]) for r in result["step_results"]],
                         [("install", "passed", 0), ("build", "failed", 3)])
        for row in result["step_results"]:
            self.assertGreaterEqual(row["elapsed_ms"], 0)
        self.assertEqual(run.call_count, 2)
        self.assertEqual((result["stage"], result["exit_code"], result["completed_steps"]), ("build", 3, 1))

    def test_ci_single_deadline_and_launch_errors(self):
        self.write_ci()
        with patch("lib.manifest_workflows.run_streamed", return_value=0) as run:
            with patch("lib.manifest_workflows.time.monotonic", side_effect=[0, 1, 10]):
                result = self.command("ci", "--timeout", "10", code=124)
            self.assertEqual(result["issue"], "wait_timeout")
            self.assertEqual(result["step_results"][-1]["status"], "timeout")
            self.assertNotIn("exit_code", result["step_results"][-1])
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

    @staticmethod
    def write_tar(path, name="app/linux", *, link=False):
        with tarfile.open(path, "w:gz", format=tarfile.GNU_FORMAT) as packed:
            info = tarfile.TarInfo(name)
            if link:
                info.type = tarfile.SYMTYPE
                info.linkname = "target"
            else:
                info.size = 4
            packed.addfile(info, BytesIO(b"game"))

    def test_generate_steam_rehearsal_and_check_depots_once(self):
        args = ("init-publishing", "--steam-app", "1000", "--depot", "1001=linux-{tag}.tar.gz",
                "--depot", "1002=win-{version}.zip", "--testing-branch", "canary", "--unwrap",
                "--version-branch", "v{major}.{minor}.x", "--stable-line", "1.10")
        plan = self.command(*args, "--dry-run")["publishing_plan"]
        self.assertFalse(self.plan.exists())
        self.assertEqual(self.command(*args)["publishing_plan"], plan)
        check = ("check", "--tag", "v1.11.0")
        self.assertIn("limited to 1.10.x", self.command(*check, code=2)["error"])
        result = self.command(*check, "--testing-only")
        self.assertTrue(result["testing_only"])
        self.assertEqual([row["branch"] for row in result["release_assets"]], ["canary"] * 2)
        self.assertNotIn("version_branch", result["release_assets"][0])
        self.command("check", "--testing-only", code=2)

        linux = self.root / "linux-v1.10.7.tar.gz"
        windows = self.root / "win-1.10.7.zip"
        self.write_tar(linux)
        with zipfile.ZipFile(windows, "w") as archive:
            archive.writestr("app/game.exe", "game")
        sums = self.root / "SHA256SUMS"
        sums.write_text("".join(hashlib.sha256(p.read_bytes()).hexdigest() + "  " + p.name + "\n"
                                for p in (linux, windows)))
        check = ("check", "--tag", "v1.10.7", "--assets-dir", ".", "--checksums", sums.name)
        with patch("hashlib.file_digest", wraps=hashlib.file_digest) as digest:
            rows = self.command(*check)["release_assets"]
            self.assertEqual(digest.call_count, 2)
        self.assertEqual({r["stage"] for r in rows}, {"live", "testing"})
        self.assertEqual({r["depot"] for r in rows}, {"1001", "1002"})
        self.assertEqual({r["version_branch"] for r in rows if r["stage"] == "live"}, {"v1.10.x"})
        for row in rows:
            self.assertEqual(row["provider"], "steam")
            self.assertEqual(row["app"], "1000")
            self.assertEqual(row["unpacked_bytes"], 4)
            self.assertEqual(row["file_count"], 1)
            self.assertTrue(row["checksum_verified"])
            self.assertTrue(row["wrapped"])
        with patch("lib.manifest_assets.MAX_BYTES", 7):
            self.assertIn("combined depot", self.command(*check, code=2)["error"])
        windows.write_bytes(b"changed")
        self.assertIn("SHA-256 mismatch", self.command(*check, code=2)["error"])

    def test_plan_init_mixed_storefronts_and_incomplete_flags(self):
        steam = ("--steam-app", "1000", "--depot", "1001=game.zip")
        for options in ((), ("--channel", "web=game.zip"), ("--itch", "studio/game"), ("--steam-app", "1000"),
                        ("--depot", "1001=game.zip"), (*steam, "--stable-line", "1.10"),
                        (*steam, "--depot", "1001=second.zip"), (*steam, "--depot", "1002=game.zip"),
                        (*steam, "--testing-branch", "default"), (*steam, "--version-branch", "latest"),
                        (*steam, "--testing-branch", "v1.2.x", "--version-branch", "v{major}.{minor}.x")):
            with self.subTest(options=options):
                self.command("init-publishing", *options, code=2)
        self.command(*self.init_args, *steam, code=2)
        self.assertFalse(self.plan.exists())
        plan = self.command(*self.init_args, *steam, "--channel", "linux=game.zip",
                            "--testing-branch", "beta")["publishing_plan"]
        self.assertEqual(plan["steam"]["full"]["depots"], {"1001": "linux"})
        self.assertEqual(len(self.command("check")["release_assets"]), 6)

    def test_plan_without_a_testing_page_gives_itch_its_own_step(self):
        result = self.command("init-publishing", "--itch", "studio/fable", "--channel", "windows=win-{tag}.zip",
                              "--steam-app", "1000", "--depot", "1001=win-{tag}.zip", "--testing-branch", "beta",
                              "--version-branch", "v{major}.{minor}.x")
        self.assertNotIn("testing_game", result["publishing_plan"]["itch"])
        self.assertIn("run in any order", " ".join(result["guidance"]))
        result = self.command("check", "--tag", "v1.2.3")
        self.assertEqual({(row["stage"], row["provider"]) for row in result["release_assets"]},
                         {("itch", "itch"), ("testing", "steam"), ("live", "steam")})
        self.assertIn("v1.2.x beside Testing", " ".join(result["guidance"]))

    def test_tar_and_checksum_failures_without_extraction(self):
        self.command("init-publishing", "--itch", "studio/game", "--channel", "web=game.tar.gz", "--unwrap")
        args = ("check", "--tag", "v1", "--assets-dir", ".")
        self.command(*args, "--testing-only", code=2)
        path = self.root / "game.tar.gz"
        for data in (b"broken", gzip.compress(tarfile.TarInfo("app/index.html").tobuf() + b"X" * 512),
                     gzip.compress(tarfile.TarInfo("app/index.html").tobuf() + bytes(512) + b"junk")):
            path.write_bytes(data)
            self.assertIn("invalid tar.gz", self.command(*args, code=2)["error"])
        for name, link in (("app/link", True), ("../escape", False), ("app/.env", False)):
            self.write_tar(path, name, link=link)
            self.assertIn("invalid tar.gz", self.command(*args, code=2)["error"])
        self.write_tar(path, "index.html")
        self.assertIn("single outer", self.command(*args, code=2)["error"])
        self.write_tar(path, "app/index.html")
        self.command(*args)
        self.assertFalse((self.root / "app").exists())
        path.write_bytes(path.read_bytes()[:-3])
        self.assertIn("invalid tar.gz", self.command(*args, code=2)["error"])
        self.write_tar(path, "app/index.html")
        sums = self.root / "SHA256SUMS"
        line = hashlib.sha256(path.read_bytes()).hexdigest() + " *game.tar.gz\n"
        check = (*args, "--checksums", sums.name)
        for data in ("", line * 2, "invalid", line.replace("game", "../game"), line.replace("game", "unmapped")):
            sums.write_text(data)
            self.command(*check, code=2)
        sums.write_text(line)
        self.command(*check)
        self.command("check", "--checksums", sums.name, code=2)
        self.command(*args, "--checksums", "../SHA256SUMS", code=2)
        sums.unlink()
        sums.symlink_to(path)
        self.command(*check, code=2)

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
        self.write_tar(linux)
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

    def test_browser_limits_and_static_dependencies_after_unwrapping(self):
        self.command(*self.init_args, "--unwrap", "--channel", "linux=fable-{version}.zip")
        args = ("check", "--tag", "v1", "--assets-dir", ".")
        web = self.root / "fable-1.zip"
        with zipfile.ZipFile(web, "w") as archive:
            archive.writestr("outer/index.html", '<script src="/game.js"></script><img src="logo.png"><audio src="absent">')
            archive.writestr("outer/Logo.png", "image")
            archive.writestr("outer/" + "a" * 241, "long")
            for i in range(1499):
                archive.writestr(f"outer/{i}", "")
        result = self.command(*args, code=2)
        for hint in ("1502", "240", "relative", "wrong case", "Logo.png", "absent"):
            self.assertIn(hint, result["error"])
        self.assertEqual({r["status"] for r in result["release_assets"] if not r["browser"]}, {"present"})
        with zipfile.ZipFile(web, "w") as archive:
            archive.writestr("outer/index.html", '<base href="./assets/"><link rel="stylesheet" href="a%20b.css?v=1#x">'
                             '<script src="../game.js"></script><img src="data:,x"><script src="https://example.org/x"></script>')
            archive.writestr("outer/assets/a b.css", "")
            archive.writestr("outer/game.js", "")
            archive.writestr("outer/" + "a" * 240, "")
        self.command(*args)

    def test_browser_byte_limits(self):
        from lib.publishing.html5 import browser_issues

        sizes = {"a": 200_000_000, "b": 200_000_000, "c": 100_000_000}
        self.assertFalse(browser_issues(sizes, b""))
        sizes["a"] += 1
        self.assertEqual(len(browser_issues(sizes, b"")), 2)

    def test_release_uses_origin_and_checks_pinned_attachment_once(self):
        self.command(*self.init_args)
        cmd = ("check", "--release", "v1")
        with patch("lib.github_maintenance._git_remote_url", return_value="git@example.org:studio/fable.git"):
            self.assertIn("GitHub origin", self.command(*cmd, code=2)["error"])
        for option in ("--tag", "--assets-dir", "--checksums"):
            self.assertIn("without", self.command(*cmd, option, "x", code=2)["error"])
        data = BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            archive.writestr("index.html", '<script src="main.js"></script>')
        blob = data.getvalue()
        asset = dict(name="fable-1.zip", state="uploaded", id=7, size=len(blob),
                     digest="sha256:" + hashlib.sha256(blob).hexdigest())
        release = dict(tag_name="v1", draft=False, prerelease=True, assets=[asset])
        with patch("lib.github_maintenance._git_remote_url", return_value="git@github.com:studio/fable.git"), \
                patch("lib.publishing.github._release_token", return_value=""), \
                patch("lib.publishing.github._metadata", return_value=release) as metadata, \
                patch("lib.publishing.github._response") as response:
            response.return_value.__enter__.return_value = BytesIO(blob)
            result = self.command(*cmd, code=2)
            self.assertIn("main.js", result["error"])
            self.assertEqual(metadata.call_args.args[0], "/repos/studio/fable/releases/tags/v1")
            self.assertEqual(response.call_count, 1)
            self.assertEqual(response.call_args.args[0], "/repos/studio/fable/releases/assets/7")
            self.assertTrue(all(row["checksum_verified"] for row in result["release_assets"]))
            response.return_value.__enter__.return_value = BytesIO(b"x" * len(blob))
            self.assertIn("SHA-256", self.command(*cmd, code=2)["error"])
            release["assets"] = []
            self.assertIn("missing", self.command(*cmd, code=2)["error"])
        self.assertFalse((self.root / asset["name"]).exists())
