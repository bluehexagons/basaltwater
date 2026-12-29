"""Tests for the repository test runner."""

from __future__ import annotations

import ast
import contextlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import run_tests
from scripts import check_development, check_package_metadata, run_debian_ci, test_inventory


class TestDevelopmentChecks(unittest.TestCase):
    def test_compile_excludes_payloads_but_rejects_maintained_syntax_errors(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for folder in ("cachyos-t3/releases/app", "lib/node_modules/package",
                           "build", "artifacts", "environment"):
                path = root / folder
                path.mkdir(parents=True)
                (path / "legacy.py").write_text('print "Python 2"\n')
            (root / "environment/pyvenv.cfg").write_text("home = /example\n")
            (root / "lib/maintained.py").write_text("value = 1\n")
            output = io.StringIO()
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                self.assertEqual(check_development.compile_sources(root), 0)
                self.assertIn("Compiled 1 maintained", output.getvalue())
                (root / "lib/maintained.py").write_text("invalid syntax !\n")
                self.assertEqual(check_development.compile_sources(root), 1)
                self.assertIn("maintained.py", output.getvalue())

    def test_compile_skips_fresh_bytecode_outside_grace_window_and_recompiles_changes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            target = root / "mod.py"
            target.write_text("value = 1\n")
            old_time = target.stat().st_mtime - 60
            os.utime(target, (old_time, old_time))
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(check_development.compile_sources(root), 0)
            with patch.object(check_development, "_compile_paths", side_effect=AssertionError("should skip")) as run_compile:
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(check_development.compile_sources(root), 0)
                run_compile.assert_not_called()
            with patch.object(check_development, "_compile_paths", return_value=None) as run_compile:
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(check_development.compile_sources(root, force=True), 0)
                run_compile.assert_called_once_with([str(target)])
            target.write_text("invalid syntax !\n")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(check_development.compile_sources(root), 1)

    @unittest.skipIf(os.name == "nt", "Symlink privileges vary on Windows")
    def test_compile_does_not_follow_external_source_links(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = parent / "checkout"
            root.mkdir()
            external = parent / "external"
            external.mkdir()
            (external / "bad.py").write_text("invalid syntax !\n")
            (root / "linked").symlink_to(external, target_is_directory=True)
            (root / "linked.py").symlink_to(external / "bad.py")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(check_development.compile_sources(root), 0)
            self.assertFalse((external / "__pycache__").exists())

    def test_dependency_check_reports_missing_modules_and_recovery(self) -> None:
        for missing in (True, False):
            with self.subTest(missing=missing):
                output = io.StringIO()
                with (patch.object(check_development.importlib.util, "find_spec",
                                   side_effect=lambda name: None if missing and name == "aiohttp" else object()),
                      contextlib.redirect_stdout(output), contextlib.redirect_stderr(output)):
                    self.assertEqual(check_development.main(["dependencies"]), int(missing))
                self.assertIn(sys.executable, output.getvalue())
                if missing:
                    self.assertIn("Missing development modules: aiohttp", output.getvalue())
                    self.assertIn(".[dev,completion]", output.getvalue())


class TestDebianCI(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.python = self.root / "python/bin/python3"
        self.node = self.root / "node/bin/node"
        for path in (self.python, self.node):
            path.parent.mkdir(parents=True)
            path.touch()
        self.enterContext(patch.object(run_debian_ci, "run_probe", return_value=SimpleNamespace(issue=None, output="v24.22.1")))

    def run_ci(self, **options):
        return run_debian_ci.run_debian_ci(str(self.python), str(self.root), node=str(self.node), **options)

    def test_modes_keep_measurements_and_full_suite_coverage_separate(self) -> None:
        for options, expected in (({}, "make check TEST_ARGS="),
                                  ({"coverage": True, "check_jobs": 2}, "make -j2 check-ci TIMINGS_JSON="),
                                  ({"node_only": True}, "make test SUITE=node TEST_ARGS=")):
            with self.subTest(options=options), patch.object(run_debian_ci.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as run:
                self.assertEqual(self.run_ci(**options), 0)
            launch = next(call for call in run.call_args_list if call.args[0][1] == "run")
            script = launch.args[0][-1]
            self.assertIn("ci_phase checks " + expected, script)
            self.assertIn("artifacts/test-timings.json", script)
            self.assertIn("mkdir -p artifacts", script)
            self.assertEqual("ci_phase distribution-python " in script, not options.get("node_only"))

    def test_registry_fallback_never_repeats_a_failed_check(self) -> None:
        pulls = 0
        def execute(command, **kwargs):
            nonlocal pulls
            if command[1] == "pull":
                pulls += 1
                if pulls == 1:
                    raise subprocess.TimeoutExpired(command, 120)
                return SimpleNamespace(returncode=1 if pulls == 2 else 0)
            return SimpleNamespace(returncode=7 if command[1] == "run" else 0)
        with patch.object(run_debian_ci.subprocess, "run", side_effect=execute) as run:
            self.assertEqual(self.run_ci(coverage=True), 7)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual([command[1] for command in commands], ["pull", "pull", "pull", "run", "rm"])
        self.assertEqual(commands[-1][-1], commands[-2][commands[-2].index("--name") + 1])

    def test_container_inherits_the_release_reference(self) -> None:
        with patch.object(run_debian_ci.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as run:
            self.assertEqual(self.run_ci(), 0)
        launch = next(call.args[0] for call in run.call_args_list if call.args[0][1] == "run")
        environment = {value for flag, value in zip(launch, launch[1:]) if flag == "--env"}
        self.assertTrue({"GITHUB_REF_TYPE", "GITHUB_REF_NAME"} <= environment)

    def test_all_registries_failing_does_not_start_checks(self) -> None:
        with patch.object(run_debian_ci.subprocess, "run", return_value=SimpleNamespace(returncode=1)) as run:
            with self.assertRaisesRegex(RuntimeError, "checks were not started"):
                self.run_ci()
        self.assertTrue(all(call.args[0][1] == "pull" for call in run.call_args_list))

    def test_timeout_removes_only_the_owned_container(self) -> None:
        def execute(command, **kwargs):
            if command[1] == "run":
                raise subprocess.TimeoutExpired(command, 900)
            return SimpleNamespace(returncode=0)
        with patch.object(run_debian_ci.subprocess, "run", side_effect=execute) as run:
            with self.assertRaises(subprocess.TimeoutExpired):
                self.run_ci()
        launch, cleanup = run.call_args_list[-2:]
        self.assertEqual(cleanup.args[0], ["docker", "rm", "--force", launch.args[0][launch.args[0].index("--name") + 1]])

    def test_invalid_modes_or_allocations_fail_before_any_external_command(self) -> None:
        for options in ({"coverage": True, "node_only": True}, {"check_jobs": True}, {"check_jobs": 3}):
            with self.subTest(options=options), patch.object(run_debian_ci.subprocess, "run") as run:
                with self.assertRaises(ValueError):
                    self.run_ci(**options)
                run.assert_not_called()


class TestPackageMetadata(unittest.TestCase):
    def test_development_versions_and_exact_or_planned_release_tag(self) -> None:
        with tempfile.TemporaryDirectory() as temp, contextlib.redirect_stdout(io.StringIO()):
            root = Path(temp)
            reference = root / "docs/reference/command-line.md"
            reference.parent.mkdir(parents=True)
            reference.write_text("basaltw setup\n")
            with patch.object(check_package_metadata, "ROOT", root):
                for version, ref_type, ref_name, planned_tag, expected in (
                    ("3.4.5rc17", "branch", "main", None, 0),
                    ("3.4.5rc0", "branch", "main", None, 1),
                    ("3.4.5rc17", "tag", "v3.4.5-rc.17", None, 0),
                    ("3.4.5rc17", "tag", "v3.4.5-rc.18", None, 1),
                    ("3.4.5", "tag", "v3.4.5", None, 0),
                    ("3.4.5", "tag", "v3.4.5-rc.0", None, 1),
                    ("3.4.5rc17", "branch", "main", "v3.4.5-rc.17", 0),
                    ("3.4.5", "branch", "main", "v3.4.5", 0),
                    ("3.4.5rc17", "branch", "main", "v3.4.5", 1),
                    ("3.4.5", "branch", "main", "3.4.5", 1),
                    ("3.4.5", "branch", "main", "", 1),
                ):
                    with self.subTest(version=version, ref_type=ref_type, ref_name=ref_name,
                                      planned_tag=planned_tag):
                        (root / "pyproject.toml").write_text(
                            f'[project]\nname = "basaltwater"\nversion = "{version}"\n'
                            '[project.scripts]\nbasaltw = "basaltwater:main"\n'
                        )
                        with patch.dict(os.environ, GITHUB_REF_TYPE=ref_type, GITHUB_REF_NAME=ref_name):
                            self.assertEqual(check_package_metadata.main(release_tag=planned_tag), expected)


class TestRunTestsSuites(unittest.TestCase):
    def test_build_named_suite(self) -> None:
        loader = unittest.TestLoader()
        suite = run_tests._build_suite(loader, [], ["smoke"])
        self.assertGreater(suite.countTestCases(), 0)

    def test_combined_suites_do_not_duplicate_test_cases(self) -> None:
        loader = unittest.TestLoader()
        suite = run_tests._build_suite(loader, [], ["smoke", "security"])
        test_ids = [test.id() for test in run_tests._iter_test_cases(suite)]
        self.assertEqual(len(test_ids), len(set(test_ids)))

    def test_domain_suites_cover_all_discovered_modules(self) -> None:
        errors = test_inventory.selection_errors(
            run_tests._REPO_ROOT, run_tests.TEST_SUITE_PATTERNS, run_tests.TEST_SUITES,
        )
        self.assertEqual(errors, [])

    def test_discovery_does_not_lose_redefined_tests(self) -> None:
        definition_re = re.compile(r"\b(?:class(?:\s|\\\r?\n)+([A-Za-z_]\w*)|def(?:\s|\\\r?\n)+(test[A-Za-z0-9_]*))")
        errors = []
        for path in sorted((run_tests._REPO_ROOT / "tests").rglob("test_*.py")):
            source = path.read_bytes()
            if source.isascii():
                names = [match.group(1) or match.group(2) for match in definition_re.finditer(source.decode("ascii"))]
                if len(names) == len(set(names)):
                    continue
            tree = ast.parse(source, filename=str(path))
            errors.extend(test_inventory.duplicate_definition_errors(tree, str(path.relative_to(run_tests._REPO_ROOT))))
        self.assertEqual(errors, [])

    def test_inventory_flags_shadowed_classes_and_methods_within_their_scope(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "tests").mkdir()
            (root / "tests/test_demo.py").write_text(
                "class First:\n"
                "    def test_case(self): pass\n"
                "    async def test_case(self): pass\n"
                "class Second:\n"
                "    def test_case(self): pass\n"
                "class First: pass\n"
            )
            report = test_inventory.inventory(root, {"core": ("tests/test_*.py",)}, {"core": ["tests.test_demo"]})
        self.assertEqual(report["errors"], [
            "Duplicate test definition: tests.test_demo.First.test_case on lines 2 and 3",
            "Duplicate test definition: tests.test_demo.First on lines 1 and 6",
        ])

    def test_inventory_reports_unowned_modules_and_stale_selections_without_imports(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "tests/nested").mkdir(parents=True)
            (root / "tests/test_owned.py").write_text("raise RuntimeError('must not import')\ndef test_one(): pass\n")
            (root / "tests/nested/test_new.py").write_text("async def test_two(): pass\n")
            report = test_inventory.inventory(root, {"core": ("tests/test_owned.py", "tests/test_removed.py")},
                                              {"core": ["tests.test_owned"], "integration": ["tests.test_removed"]})
        self.assertEqual(report["modules"], 2)
        self.assertEqual(report["definitions"], 2)
        self.assertEqual(report["errors"], [
            "Unowned test module: tests.nested.test_new",
            "Stale selector in integration: tests.test_removed",
            "Empty pattern in core: tests/test_removed.py",
        ])

    def test_list_suites_output(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            rc = run_tests.main(["--list-suites"])
        self.assertEqual(rc, 0)
        output = stdout.getvalue()
        self.assertIn("smoke", output)
        self.assertIn("proxmox", output)
        self.assertIn("module(s)", output)
        self.assertNotIn("tests.test_", output)


    def test_unknown_suite_points_to_modules_that_cover_the_area(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as stopped:
            run_tests.main(["--suite", "publishing"])
        self.assertEqual(stopped.exception.code, 2)
        self.assertRegex(stderr.getvalue(), r"\d+ test modules match '\*publishing\*' in core, web")

    def test_quick_suite_check_rejects_an_unowned_module(self) -> None:
        for errors, status in (([], 0), (["Unowned test module: tests.test_new"], 1)):
            output = io.StringIO()
            with (self.subTest(status=status), patch.object(test_inventory, "selection_errors", return_value=errors),
                  patch.object(test_inventory, "inventory", side_effect=AssertionError("parsed tests")),
                  contextlib.redirect_stdout(output), contextlib.redirect_stderr(output)):
                self.assertEqual(test_inventory.main(["--suites"]), status)
            self.assertTrue(all(error in output.getvalue() for error in errors))
            self.assertEqual("TEST_SUITE_PATTERNS" in output.getvalue(), bool(errors))


class TestRunTestsWorkers(unittest.TestCase):
    """Run small fixture modules in real worker processes."""

    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "tests").mkdir()
        for source in ("lib", "tests/expensive_support.py", "tests/__init__.py"):
            if (run_tests._REPO_ROOT / source).exists():
                (self.root / source).symlink_to(run_tests._REPO_ROOT / source)
        # A copy resolves its own location, so it finds these fixtures.
        (self.root / "run_tests.py").write_bytes((run_tests._REPO_ROOT / "run_tests.py").read_bytes())
        self.write("good", "    def test_pass(self): pass\n    @unittest.skip('later')\n    def test_skip(self): pass\n")
        self.write("bad", "    def test_fail(self):\n        print('captured detail')\n        for value in (1, 2):\n"
                          "            with self.subTest(value=value): self.assertEqual(value, 1)\n")

    def write(self, name: str, body: str) -> None:
        (self.root / f"tests/test_{name}.py").write_text(f"import os, unittest\nclass Case(unittest.TestCase):\n{body}")

    def run_tests(self, *arguments: str) -> tuple[int, str]:
        process = subprocess.run([sys.executable, "run_tests.py", *arguments], cwd=self.root, text=True,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
        return process.returncode, process.stdout

    @unittest.skipIf(os.name == "nt", "The runner needs POSIX")
    def test_workers_and_one_process_report_the_same_results(self) -> None:
        reports = []
        for jobs in ("1", "2"):
            status, output = self.run_tests("--jobs", jobs, "--show-output", "--timings-json", str(self.root / jobs))
            self.assertEqual(status, 1, output)
            self.assertIn("AssertionError: 2 != 1", output)
            self.assertIn("captured detail", output)
            self.assertIn("Tests failed: 1 failures, 0 errors, 1 skipped", output)
            rerun = output.rpartition("python3 run_tests.py ")[2].split()
            self.assertEqual(len(rerun), 1)
            self.assertIn("test_bad.Case.test_fail", rerun[0])
            self.assertEqual(self.run_tests(*rerun)[0], 1)
            report = json.loads((self.root / jobs).read_text())
            reports.append({key: report[key] for key in ("tests_run", "skipped", "failures", "errors", "successful")}
                           | {"tests": sorted(test["id"].removeprefix("tests.") for test in report["tests"])})
        self.assertEqual(reports[0], reports[1])
        status, output = self.run_tests("-j2", "test_g*", "tests/test_good.py", "tests.test_good.Case.test_pass")
        self.assertEqual(status, 0, output)
        self.assertIn("2 run, 1 skipped", output)

    @unittest.skipIf(os.name == "nt", "The runner needs POSIX")
    def test_workers_import_every_module_before_running_tests(self) -> None:
        # A lazy import under another module's mock would keep the mock.
        (self.root / "tests/shared_helper.py").write_text("from os.path import join\n")
        self.write("a_patches", "    def test_patch(self):\n        from unittest.mock import patch\n"
                                "        with patch('os.path.join', None): import tests.shared_helper\n")
        (self.root / "tests/test_b_uses.py").write_text(
            "import unittest\nimport tests.shared_helper as helper\nclass Case(unittest.TestCase):\n"
            "    def test_real(self): self.assertEqual(helper.join('a', 'b'), 'a/b')\n")
        (self.root / "tests/test_bad.py").unlink()
        for jobs in ("1", "2"):
            status, output = self.run_tests("--jobs", jobs, "test_a_patches", "test_b_uses", "test_good")
            self.assertEqual(status, 0, output)

    @unittest.skipIf(os.name == "nt", "The runner needs POSIX")
    def test_a_run_cannot_reach_the_account_that_starts_it(self) -> None:
        account = self.root / "account"
        account.mkdir()
        self.write("account", """\
    def test_1_changes(self):
        from lib import concurrency, workspace
        self.assertEqual(workspace.get_workspace_dir(), os.path.expanduser("~/.config/basaltwater"))
        for name in ("GH_CONFIG_DIR", "GH_TOKEN", "SSH_CLIENT", "SSH_CONNECTION",
                     "SSH_ORIGINAL_COMMAND", "SSH_TTY", "XDG_STATE_HOME"):
            self.assertNotIn(name, os.environ)
        workspace.ensure_workspace_dir()
        workspace.set_workspace_dir("/fixture")
        if os.getuid():  # Root shares one fixed lock directory with its services.
            path = concurrency.resource_lock_path("fixture", "resource")
            self.assertTrue(path.startswith(os.path.dirname(os.path.expanduser("~")) + "/"), path)
        with open(os.environ["FIXTURE_REPORT"], "a") as report: print(os.path.expanduser("~"), file=report)
    def test_2_starts_clean(self): self.assertNotIn("BASALTWATER_WORKSPACE", os.environ)
""")
        report = self.root / "homes"
        with patch.dict(os.environ, {
                "HOME": str(account), "FIXTURE_REPORT": str(report), "GH_TOKEN": "fixture",
                "SSH_CLIENT": "192.0.2.10 54321 22", "SSH_CONNECTION": "192.0.2.10 54321 192.0.2.20 22",
                "SSH_ORIGINAL_COMMAND": "fixture", "SSH_TTY": "/dev/pts/0", **{
                name: str(account / name) for name in ("BASALTWATER_WORKSPACE", "GH_CONFIG_DIR", "XDG_STATE_HOME")}}):
            for jobs in ("1", "2"):
                status, output = self.run_tests("--jobs", jobs, "test_account", "test_good")
                self.assertEqual(status, 0, output)
        self.assertEqual(list(account.iterdir()), [])
        homes = report.read_text().splitlines()
        self.assertEqual(len(set(homes)), 2)
        self.assertFalse(any(Path(home).parent.exists() for home in homes))

    @unittest.skipIf(os.name == "nt", "The runner needs POSIX")
    def test_a_lost_worker_or_bad_selection_cannot_report_success(self) -> None:
        self.write("exit", "    def test_exit(self): os._exit(0)\n")
        status, output = self.run_tests("--jobs", "2")
        self.assertEqual(status, 2, output)
        self.assertIn("worker exited early", output)
        self.assertNotIn("All tests passed", output)
        for arguments, message in ((["test_absent"], "Could not resolve"), (["absent*"], "No test module matches"),
                                   (["--verbose"], "cannot be combined"), (["--expensive", "all"], "cannot be combined")):
            with self.subTest(arguments=arguments):
                status, output = self.run_tests("--jobs", "2", *arguments)
                self.assertEqual(status, 2, output)
                self.assertIn(message, output)

    def test_jobs_auto_and_constrained_host_guardrail(self) -> None:
        constrained = {
            "recommended_parallel_jobs": 1,
            "summary_line": "3 CPUs, 4.8 GiB RAM — prefer serial tests/builds (JOBS=1)",
        }
        large = {
            "recommended_parallel_jobs": 4,
            "summary_line": "12 CPUs, 32.0 GiB RAM — up to 4 parallel workers fit current headroom",
        }
        self.assertEqual(run_tests._parse_jobs_value("auto"), (0, True))
        self.assertEqual(run_tests._parse_jobs_value("4"), (4, False))
        with self.assertRaises(ValueError):
            run_tests._parse_jobs_value("0")

        with patch.object(run_tests, "_compute_resource_summary", return_value=constrained):
            self.assertEqual(
                run_tests._resolve_effective_jobs(0, auto=True, force=False, module_count=20), 1,
            )
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                self.assertEqual(
                    run_tests._resolve_effective_jobs(4, auto=False, force=False, module_count=20), 1,
                )
            self.assertIn("Reducing --jobs from 4 to 1", stderr.getvalue())
            self.assertIn("--force-jobs", stderr.getvalue())
            self.assertEqual(
                run_tests._resolve_effective_jobs(4, auto=False, force=True, module_count=20), 4,
            )
            # Small fixture selections keep explicit --jobs so worker tests still exercise forks.
            self.assertEqual(
                run_tests._resolve_effective_jobs(2, auto=False, force=False, module_count=2), 2,
            )

        with patch.object(run_tests, "_compute_resource_summary", return_value=large):
            self.assertEqual(
                run_tests._resolve_effective_jobs(0, auto=True, force=False, module_count=20), 4,
            )
            self.assertEqual(
                run_tests._resolve_effective_jobs(4, auto=False, force=False, module_count=20), 4,
            )


class TestRunTestsExpensivePrereqs(unittest.TestCase):
    def test_all_expands_to_known_prereq_categories(self) -> None:
        categories = run_tests._requested_prereq_categories(["all"])
        self.assertIn("live_proxmox", categories)

    def test_live_proxmox_prereq_check_reports_missing_env(self) -> None:
        stdout = io.StringIO()
        with _env_unset("PROXMOX_TEST_HOST"), \
             _env_unset("PROXMOX_TEST_IP"), \
             contextlib.redirect_stdout(stdout):
            rc = run_tests.main(["--check-prereqs", "--expensive", "live_proxmox"])
        self.assertEqual(rc, 2)
        output = stdout.getvalue()
        self.assertIn("live_proxmox", output)
        self.assertIn("PROXMOX_TEST_HOST", output)
        self.assertIn("PROXMOX_TEST_IP", output)

    def test_live_proxmox_lxc_prereq_check_requires_template(self) -> None:
        stdout = io.StringIO()
        with patch.dict(os.environ, {"PROXMOX_TEST_GUEST_TYPE": "lxc"}), \
             _env_unset("PROXMOX_TEST_HOST"), \
             _env_unset("PROXMOX_TEST_TEMPLATE"), \
             contextlib.redirect_stdout(stdout):
            rc = run_tests.main(["--check-prereqs", "--expensive", "live_proxmox"])
        self.assertEqual(rc, 2)
        output = stdout.getvalue()
        self.assertIn("live_proxmox", output)
        self.assertIn("PROXMOX_TEST_HOST", output)
        self.assertIn("PROXMOX_TEST_TEMPLATE", output)


class TestRunTestsDurations(unittest.TestCase):
    def test_suite_time_includes_class_fixtures_outside_test_case_timings(self) -> None:
        result = run_tests.TimedTextTestResult(io.StringIO(), True, 0)
        case = unittest.FunctionTestCase(lambda: None)
        with patch.object(run_tests.time, "perf_counter", side_effect=[10, 12, 15, 18]):
            result.startTestRun()
            result.startTest(case)
            result.stopTest(case)
            result.stopTestRun()
        self.assertEqual(result.total_duration, 8)
        self.assertEqual(result.test_durations, [(3, case.id())])

    def test_json_timings_include_results_even_on_failure_without_captured_secrets(self) -> None:
        class Sample(unittest.TestCase):
            def test_failure(self):
                print("secret captured output")
                self.fail("secret traceback")

            @unittest.skip("private skip reason")
            def test_skip(self):
                pass

        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "timings.json"
            with (patch.object(run_tests, "_build_suite", return_value=unittest.defaultTestLoader.loadTestsFromTestCase(Sample)),
                  contextlib.redirect_stdout(io.StringIO())):
                self.assertEqual(run_tests.main(["--timings-json", str(path)]), 1)
            report = json.loads(path.read_text())
        self.assertEqual((report["tests_run"], report["skipped"], report["failures"]), (2, 1, 1))
        self.assertFalse(report["successful"])
        self.assertEqual(len(report["tests"]), 2)
        self.assertGreaterEqual(report["suite_seconds"], report["test_case_seconds"])
        self.assertNotIn("secret captured output", json.dumps(report))
        self.assertNotIn("secret traceback", json.dumps(report))
        self.assertNotIn("private skip reason", json.dumps(report))

    def test_unwritable_report_path_is_rejected_before_tests_start(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            with (patch.object(run_tests, "_build_suite") as build,
                  contextlib.redirect_stderr(io.StringIO())):
                self.assertEqual(run_tests.main(["--timings-json", str(Path(temporary) / "missing/report.json")]), 2)
            build.assert_not_called()

    def test_duration_output_can_be_requested(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            rc = run_tests.main(["--durations", "1", "test_expensive_support"])
        self.assertEqual(rc, 0)
        self.assertIn("Slowest 1 tests:", stdout.getvalue())
        self.assertIn("Slowest 1 modules:", stdout.getvalue())
        self.assertIn("Total test time:", stdout.getvalue())

    def test_module_totals_rank_accumulated_cost_without_hiding_slow_tests(self) -> None:
        result = run_tests.TimedTextTestResult(io.StringIO(), True, 0)
        result.test_durations = [
            (3.0, "tests.single.Contract.test_one"),
            (2.0, "tests.repeated.First.test_one"),
            (2.0, "tests.repeated.Second.test_two"),
        ]
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            run_tests._print_durations(result, 1)
        output = stdout.getvalue()
        self.assertIn("Total test time: 7.000s", output)
        self.assertIn("4.000s      2 tests  tests.repeated", output)
        self.assertIn("3.000s  tests.single.Contract.test_one", output)
        self.assertNotIn("tests.repeated.First.test_one", output)


class TestRunTestsSelectors(unittest.TestCase):
    def test_file_stems_and_extensions_are_case_insensitive(self) -> None:
        loader = unittest.TestLoader()
        expected = run_tests._resolve_selector(loader, "test_expensive_support")
        actual = run_tests._resolve_selector(loader, "TEST_EXPENSIVE_SUPPORT.PY")
        self.assertEqual(
            [test.id() for test in run_tests._iter_test_cases(actual)],
            [test.id() for test in run_tests._iter_test_cases(expected)],
        )

    def test_windows_file_separators_work_on_linux(self) -> None:
        loader = unittest.TestLoader()
        expected = run_tests._resolve_selector(loader, "tests.test_expensive_support")
        actual = run_tests._resolve_selector(loader, "tests\\test_expensive_support.py")
        self.assertEqual(
            [test.id() for test in run_tests._iter_test_cases(actual)],
            [test.id() for test in run_tests._iter_test_cases(expected)],
        )

    def test_missing_selector_is_a_usage_error_without_a_test_run(self) -> None:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            status = run_tests.main(["test_selector_that_does_not_exist"])
        self.assertEqual(status, 2)
        self.assertIn("Could not resolve test selector", stderr.getvalue())
        self.assertNotIn("All tests passed", stdout.getvalue())

    def test_module_with_no_tests_cannot_report_success(self) -> None:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            status = run_tests.main(["tests.expensive_support"])
        self.assertEqual(status, 2)
        self.assertIn("no test cases", stderr.getvalue())
        self.assertNotIn("All tests passed", stdout.getvalue())

    def test_empty_discovery_or_named_suite_cannot_report_success(self) -> None:
        for arguments in ([], ["--suite", "all"]):
            with self.subTest(arguments=arguments):
                stdout, stderr = io.StringIO(), io.StringIO()
                with (
                    patch.object(run_tests, "_build_suite", return_value=unittest.TestSuite()),
                    contextlib.redirect_stdout(stdout),
                    contextlib.redirect_stderr(stderr),
                ):
                    status = run_tests.main(arguments)
                self.assertEqual(status, 2)
                self.assertIn("No tests selected", stderr.getvalue())
                self.assertNotIn("All tests passed", stdout.getvalue())

    def test_failed_lookup_does_not_poison_a_later_valid_selection(self) -> None:
        loader = unittest.TestLoader()
        with self.assertRaises(RuntimeError):
            run_tests._resolve_selector(loader, "test_selector_that_does_not_exist")
        self.assertEqual(loader.errors, [])
        suite = run_tests._resolve_selector(loader, "tests.test_expensive_support.TestCategoryGating.test_category_env_var")
        self.assertEqual(suite.countTestCases(), 1)


class TestRunTestsOutput(unittest.TestCase):
    def test_failure_report_does_not_include_captured_output_by_default(self) -> None:
        class NoisyFailure(unittest.TestCase):
            def test_failure(self) -> None:
                print("large task log that should stay captured")
                self.fail("expected failure")

        stdout = io.StringIO()
        with patch.object(
            run_tests,
            "_build_suite",
            return_value=unittest.TestSuite([NoisyFailure("test_failure")]),
        ), contextlib.redirect_stdout(stdout):
            rc = run_tests.main([])

        self.assertEqual(rc, 1)
        self.assertIn("expected failure", stdout.getvalue())
        self.assertNotIn("large task log", stdout.getvalue())

    def test_requested_output_keeps_recent_unicode_diagnostics_with_a_bound(self) -> None:
        class NoisyFailure(unittest.TestCase):
            def test_failure(self) -> None:
                print("old diagnostic")
                print("\U0001f30a" * (256 * 1024))
                sys.stderr.write("recent diagnostic\n")
                self.fail("expected failure")

        stdout = io.StringIO()
        with patch.object(
            run_tests, "_build_suite",
            return_value=unittest.TestSuite([NoisyFailure("test_failure")]),
        ), contextlib.redirect_stdout(stdout):
            rc = run_tests.main(["--show-output"])

        output = stdout.getvalue()
        self.assertEqual(rc, 1)
        self.assertIn("expected failure", output)
        self.assertIn("Earlier test output omitted", output)
        self.assertIn("recent diagnostic", output)
        self.assertNotIn("old diagnostic", output)
        self.assertLess(len(output), 256 * 1024 + 4096)

    def test_requested_small_output_remains_complete(self) -> None:
        class Failure(unittest.TestCase):
            def test_failure(self) -> None:
                print("first diagnostic")
                sys.stderr.write("last diagnostic\n")
                self.fail("expected failure")

        stdout = io.StringIO()
        with patch.object(
            run_tests, "_build_suite",
            return_value=unittest.TestSuite([Failure("test_failure")]),
        ), contextlib.redirect_stdout(stdout):
            rc = run_tests.main(["--show-output"])

        self.assertEqual(rc, 1)
        self.assertIn("first diagnostic\nlast diagnostic\n", stdout.getvalue())
        self.assertNotIn("Earlier test output omitted", stdout.getvalue())

    def test_requested_tail_handles_incremental_writes_then_a_large_replacement(self) -> None:
        output = run_tests._TestOutput(32)
        content = "initial diagnostic" * 3
        output.write(content)
        for character in "new diagnostics " * 5:
            output.write(character)
            content += character
            self.assertEqual(output.getvalue(),
                             f"[Earlier test output omitted: {len(content) - 32} characters]\n" + content[-32:])
        replacement = "replacement diagnostic" * 3
        output.write(replacement)
        content += replacement
        self.assertEqual(output.getvalue(),
                         f"[Earlier test output omitted: {len(content) - 32} characters]\n" + content[-32:])

    def test_discarded_output_does_not_hide_invalid_text_writes(self) -> None:
        class InvalidOutput(unittest.TestCase):
            def test_output(self) -> None:
                sys.stdout.write(b"invalid text output")

        stdout = io.StringIO()
        with patch.object(
            run_tests, "_build_suite",
            return_value=unittest.TestSuite([InvalidOutput("test_output")]),
        ), contextlib.redirect_stdout(stdout):
            rc = run_tests.main([])
        self.assertEqual(rc, 1)
        self.assertIn("TypeError", stdout.getvalue())


class _env_unset:
    def __init__(self, key: str) -> None:
        self.key = key
        self._previous: object = None

    def __enter__(self) -> None:
        self._previous = os.environ.get(self.key)
        os.environ.pop(self.key, None)

    def __exit__(self, *exc) -> None:
        if self._previous is not None:
            os.environ[self.key] = str(self._previous)


if __name__ == "__main__":
    unittest.main()
