#!/usr/bin/env python3
"""Test runner for basaltwater.

By default, live Proxmox round-trips are skipped. Opt in with
``--expensive CATEGORY`` (repeatable) or
``--expensive all``.

Examples:
    ./run_tests.py                                  # full default suite, concise output
    ./run_tests.py -v                               # verbose
    ./run_tests.py --suite smoke                    # quick high-value checks
    ./run_tests.py --suite proxmox                  # mocked Proxmox + skipped live test
    ./run_tests.py --jobs 4                         # full suite in four worker processes
    ./run_tests.py 'test_publishing*'               # every module matching a pattern
    ./run_tests.py test_proxmox_manage              # one test module
    ./run_tests.py tests.test_proxmox_manage.TestHealthCheck   # one class
    ./run_tests.py --durations 20                   # show slowest tests
    ./run_tests.py --list-suites                    # show named suites
    ./run_tests.py --list-categories                # show known expensive categories
    ./run_tests.py --check-prereqs --expensive live_proxmox
    PROXMOX_TEST_HOST=192.0.2.10 PROXMOX_TEST_GUEST_TYPE=vm PROXMOX_TEST_IP=192.0.2.50/24 \
        ./run_tests.py --expensive live_proxmox tests.test_proxmox_live
    ./run_tests.py --expensive live_proxmox \
        tests.test_proxmox_live                     # run a real Proxmox guest round-trip
    ./run_tests.py --expensive all                  # run everything including expensive

Selectors are matched case-insensitively against test module file names. They
can contain ``*``, ``?`` and ``[...]``. A fully-qualified
``tests.module.Class.method`` selector is loaded directly.
"""

from __future__ import annotations

import argparse
from collections import deque
from contextlib import contextmanager, nullcontext
from fnmatch import fnmatchcase
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from io import StringIO, TextIOBase
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

# Make `tests/` importable when running from the repo root.
_REPO_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(_REPO_ROOT))

from tests.expensive_support import (  # noqa: E402  (after sys.path tweak)
    EXPENSIVE_ENV_VAR,
    KNOWN_CATEGORIES,
    category_env_var,
)
from lib.cli_parser import enable_cached_argparse_gettext  # noqa: E402
from lib.diagnostic_redaction import redact_diagnostic_text  # noqa: E402
from lib.validation import validate_filesystem_path  # noqa: E402


TEST_SUITE_PATTERNS: dict[str, tuple[str, ...]] = {
    "agent": (
        "tests/test_agent_*.py",
        "tests/test_archive_reference_index.py",
        "tests/test_browser_automation.py",
        "tests/test_cachyos_*.py",
        "tests/test_cleanup_codex_sessions.py",
        "tests/test_device_pairing.py",
        "tests/test_git_credentials.py",
        "tests/test_maintenance_gateway.py",
        "tests/test_t3_agent_skills.py",
        "tests/test_t3_lan.py",
        "tests/test_t3code_admin_pair.py",
        "tests/test_t3code_steps.py",
        "tests/test_t3code_systemd_paths.py",
        "tests/test_workspace_cli.py",
        "tests/test_user_paths.py",
    ),
    "core": (
        "tests/test_batch.py",
        "tests/test_publishing*.py",
        "tests/test_arg_parser_hosted.py",
        "tests/test_development_tool_bundles.py",
        "tests/test_atomic_io.py",
        "tests/test_benchmark_development.py",
        "tests/test_cache.py",
        "tests/test_channel_manager.py",
        "tests/test_refresh.py",
        "tests/test_config*.py",
        "tests/test_setup_arguments.py",
        "tests/test_completions.py",
        "tests/test_credentials.py",
        "tests/test_display.py",
        "tests/test_doc_links.py",
        "tests/test_cli_docs.py",
        "tests/test_command_results.py",
        "tests/test_expensive_support.py",
        "tests/test_interactive_shell.py",
        "tests/test_live_checks.py",
        "tests/test_logging_utils.py",
        "tests/test_machine_state.py",
        "tests/test_notifications.py",
        "tests/test_operation_*.py",
        "tests/test_package_update_errors.py",
        "tests/test_plugin_registry.py",
        "tests/test_program_imports.py",
        "tests/test_progress*.py",
        "tests/test_project_manifest.py",
        "tests/test_manifest_init.py",
        "tests/test_manifest_rehearsal.py",
        "tests/test_manifest_site_check.py",
        "tests/test_manifest_survey.py",
        "tests/test_manifest_workflows.py",
        "tests/test_node_toolchain.py",
        "tests/test_node_runtime_ownership.py",
        "tests/test_podman_network_steps.py",
        "tests/test_remote_utils.py",
        "tests/test_run_tests.py",
        "tests/test_setup_packages.py",
        "tests/test_setup_report.py",
        "tests/test_source_revision.py",
        "tests/test_systemd_*.py",
        "tests/test_recall.py",
        "tests/test_sysadmin_cli.py",
        "tests/test_sysadmin_handlers.py",
        "tests/test_sysadmin_user*.py",
        "tests/test_update_policy.py",
        "tests/test_release_archive.py",
        "tests/test_user_rename.py",
        "tests/test_validation.py",
        "tests/test_validators.py",
    ),
    "desktop": (
        "tests/test_accessibility_recording.py",
        "tests/test_blender_setup.py",
        "tests/test_browser_steps.py",
        "tests/test_development_tool_bundles.py",
        "tests/test_desktop_accessibility.py",
        "tests/test_desktop_apps.py",
        "tests/test_desktop_blocking_check.py",
        "tests/test_desktop_control.py",
        "tests/test_desktop_followup.py",
        "tests/test_desktop_gamepad.py",
        "tests/test_desktop_pointer_gestures.py",
        "tests/test_desktop_output.py",
        "tests/test_desktop_paced_window.py",
        "tests/test_desktop_physical_keys.py",
        "tests/test_desktop_recipes.py",
        "tests/test_desktop_session.py",
        "tests/test_desktop_smoke.py",
        "tests/test_desktop_team.py",
        "tests/test_desktop_wait.py",
        "tests/test_native_desktop.py",
        "tests/test_native_keyboard.py",
        "tests/test_node_session_adapter.py",
        "tests/test_development_inventory.py",
        "tests/test_desktop_native_visuals.py",
        "tests/test_desktop_qa_media.py",
        "tests/test_desktop_share_crop.py",
        "tests/test_desktop_recording_window.py",
        "tests/test_desktop_action_timing.py",
        "tests/test_desktop_research_workspace.py",
        "tests/test_desktop_research_report.py",
        "tests/test_desktop_seat_handoff.py",
        "tests/test_local_playtest_view.py",
        "tests/test_desktop_learning_records.py",
        "tests/test_desktop_corpus.py",
        "tests/test_desktop_perception.py",
        "tests/test_desktop_conditional.py",
        "tests/test_kiosk*.py",
        "tests/test_firmware.py",
        "tests/test_game_development.py",
        "tests/test_go_setup.py",
        "tests/test_godot*.py",
        "tests/test_rdp_validation.py",
        "tests/test_xfce_config.py",
        "tests/test_xrdp*.py",
    ),
    "deployment": (
        "tests/test_audit_regressions.py",
        "tests/test_build_*.py",
        "tests/test_github_api.py",
        "tests/test_github_runner*.py",
        "tests/test_common_steps.py",
        "tests/test_deploy*.py",
        "tests/test_install*.py",
        "tests/test_legacy_deployment.py",
        "tests/test_manifest_deploy.py",
        "tests/test_node_setup.py",
        "tests/test_orchestrator_bootstrap.py",
        "tests/test_patch_command.py",
        "tests/test_python_setup.py",
        "tests/test_release_management.py",
        "tests/test_remote_setup.py",
        "tests/test_required_setup_failures.py",
        "tests/test_setup_common.py",
        "tests/test_setup_dry_run.py",
        "tests/test_setup_reboot.py",
        "tests/test_upgrade_safety.py",
        "tests/test_uv_install.py",
        "tests/test_wheel_artifact.py",
    ),
    "network": (
        "tests/test_headscale*.py",
        "tests/test_unbound*.py",
        "tests/test_apt_sources.py",
        "tests/test_cloudflare*.py",
        "tests/test_mdns.py",
        "tests/test_network*.py",
        "tests/test_ssh_enrollment.py",
        "tests/test_ssh_utils.py",
    ),
    "proxmox": (
        "tests/test_arg_parser_hosted.py",
        "tests/test_cloud_images.py",
        "tests/test_cluster_update.py",
        "tests/test_network_proxmox.py",
        "tests/test_node_setup.py",
        "tests/test_provisioning_cache.py",
        "tests/test_proxmox_*.py",
        "tests/test_vm_*.py",
    ),
    "security": (
        "tests/test_access_filters.py",
        "tests/test_agent_security_*.py",
        "tests/test_auth_failure_bans.py",
        "tests/test_diagnostic_redaction.py",
        "tests/test_firewall_output.py",
        "tests/test_git_samba_boundaries.py",
        "tests/test_samba*.py",
        "tests/test_security_activity.py",
        "tests/test_security_steps.py",
        "tests/test_privilege_*.py",
        "tests/test_secret_*.py",
        "tests/test_shell_safety.py",
        "tests/test_smb_mount_hardening.py",
        "tests/test_ssh_*.py",
        "tests/test_ufw_ingress.py",
    ),
    "services": (
        "tests/service_tools/test_*.py",
        "tests/test_codex_auth_maintenance.py",
        "tests/test_github_maintenance.py",
        "tests/test_local_cli.py",
        "tests/test_maintenance_results.py",
        "tests/test_maintenance_systemd.py",
        "tests/test_kernel_restart.py",
        "tests/test_setup_maintenance.py",
    ),
    "storage": (
        "tests/service_tools/test_scrub_par2.py",
        "tests/service_tools/test_storage_ops.py",
        "tests/service_tools/test_sync_rsync.py",
        "tests/service_tools/test_user_cache_maintenance.py",
        "tests/service_tools/test_user_cache_launcher.py",
        "tests/test_backup_config.py",
        "tests/test_backup_views.py",
        "tests/test_disk_utils.py",
        "tests/test_scrub_par2.py",
        "tests/test_storage*.py",
        "tests/test_mount_utils.py",
        "tests/test_swap*.py",
        "tests/test_syncthing*.py",
    ),
    "web": (
        "tests/test_antistatic_steps.py",
        "tests/test_cloudflare*.py",
        "tests/test_gogs*.py",
        "tests/test_homebox.py",
        "tests/test_basaltwater_web.py",
        "tests/test_manifest_deploy.py",
        "tests/test_nginx_config.py",
        "tests/test_nginx_validation.py",
        "tests/test_ssl_steps.py",
        "tests/test_static_web_publish.py",
        "tests/test_web*.py",
    ),
}


def _discover_test_files() -> tuple[dict[str, str], dict[str, list[tuple[str, str]]]]:
    """Walk tests/ once and index by exact relative path and parent directory."""
    by_path: dict[str, str] = {}
    by_dir: dict[str, list[tuple[str, str]]] = {}
    tests_root = _REPO_ROOT / "tests"
    if not tests_root.is_dir():
        return by_path, by_dir
    for dirpath, dirnames, filenames in os.walk(tests_root):
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
        rel_dir = os.path.relpath(dirpath, _REPO_ROOT).replace(os.sep, "/")
        prefix = rel_dir.replace("/", ".")
        entries = by_dir.setdefault(rel_dir, [])
        for name in sorted(filenames):
            if not (name.startswith("test_") and name.endswith(".py")):
                continue
            rel_path = f"{rel_dir}/{name}"
            selector = f"{prefix}.{name[:-3]}"
            by_path[rel_path] = selector
            entries.append((name, selector))
    return by_path, by_dir


_DISCOVERED_TEST_PATHS, _DISCOVERED_TEST_DIRS = _discover_test_files()


def _discover_pattern_suite(patterns: tuple[str, ...]) -> list[str]:
    """Return dotted test-module selectors matching the supplied patterns."""
    selectors: list[str] = []
    seen: set[str] = set()
    for pattern in patterns:
        if "**" in pattern:
            matches = [
                ".".join(path.relative_to(_REPO_ROOT).with_suffix("").parts)
                for path in sorted(_REPO_ROOT.glob(pattern))
                if path.is_file() and path.name.startswith("test_")
            ]
        elif not any(ch in pattern for ch in "*?["):
            selector = _DISCOVERED_TEST_PATHS.get(pattern)
            matches = [selector] if selector is not None else []
        else:
            parent, _, leaf = pattern.rpartition("/")
            if not any(ch in parent for ch in "*?["):
                matches = [
                    selector
                    for name, selector in _DISCOVERED_TEST_DIRS.get(parent, ())
                    if fnmatchcase(name, leaf)
                ]
            else:
                matches = [
                    ".".join(path.relative_to(_REPO_ROOT).with_suffix("").parts)
                    for path in sorted(_REPO_ROOT.glob(pattern))
                    if path.is_file() and path.name.startswith("test_")
                ]
        for selector in matches:
            if selector not in seen:
                selectors.append(selector)
                seen.add(selector)
    return selectors


TEST_SUITES: dict[str, list[str]] = {
    "smoke": [
        "tests.test_run_tests",
        "tests.test_config",
        "tests.test_validation",
        "tests.test_proxmox_hosts",
        "tests.test_proxmox_manage",
        "tests.test_proxmox_cli",
        "tests.test_expensive_support",
    ],
    "integration": [
        "tests.test_deploy_utils",
        "tests.test_legacy_deployment",
        "tests.test_orchestrator_bootstrap",
        "tests.test_remote_setup",
        "tests.test_remote_utils",
        "tests.test_setup_common",
        "tests.test_proxmox_node",
        "tests.test_upgrade_safety",
    ],
    # Execute generated JavaScript under each supported Node runtime. The
    # primary CI job still runs every Python and JavaScript test with coverage.
    "node": [
        "tests.test_agent_t3_service_env",
        "tests.test_agent_visual_batch",
        "tests.test_agent_visuals",
        "tests.test_agent_context_plugin",
        "tests.test_web_guacamole_browser",
        "tests.test_web_panel_ca",
        "tests.test_node_session_adapter",
    ],
    **{
        name: _discover_pattern_suite(patterns)
        for name, patterns in TEST_SUITE_PATTERNS.items()
    },
    "all": [],
}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the basaltwater test suite.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "selectors",
        nargs="*",
        help=(
            "Optional test selectors: file stems (test_proxmox_manage), "
            "patterns ('test_proxmox_*'), module dotted paths "
            "(tests.test_proxmox_manage), or fully qualified test ids."
        ),
    )
    parser.add_argument(
        "-j", "--jobs", default="1", metavar="N|auto",
        help=(
            "Run test modules in N worker processes (1-32, 'auto', default 1). "
            "On constrained hosts, multi-module runs automatically clamp to safe headroom unless --force-jobs is set."
        ),
    )
    parser.add_argument(
        "--force-jobs", action="store_true",
        help="Honor an explicit --jobs N even when it exceeds this host's recommended concurrency headroom.",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true",
        help="Verbose test output (does not suppress basaltwater console logs).",
    )
    parser.add_argument(
        "--show-output",
        action="store_true",
        help="Include the last 256 Ki characters of test stdout/stderr on failure.",
    )
    parser.add_argument(
        "--expensive",
        action="append",
        metavar="CATEGORY",
        default=[],
        help=(
            "Enable an expensive test category. Repeatable. "
            "Use 'all' to enable every expensive test."
        ),
    )
    parser.add_argument(
        "--suite",
        action="append",
        metavar="SUITE",
        default=[],
        help=(
            "Run a named suite. Repeatable. "
            f"Choices: {', '.join(sorted(TEST_SUITES))}."
        ),
    )
    parser.add_argument(
        "--durations",
        type=int,
        metavar="N",
        default=0,
        help="Show the N slowest modules and tests after the run.",
    )
    parser.add_argument(
        "--timings-json",
        metavar="PATH",
        help="Write test timings and result counts as JSON (also on test failure).",
    )
    parser.add_argument(
        "--check-prereqs",
        action="store_true",
        help=(
            "Check prerequisites for requested expensive categories and exit. "
            "Useful before destructive live tests."
        ),
    )
    parser.add_argument(
        "--list-suites", action="store_true",
        help="List named suites and module counts, then exit.",
    )
    parser.add_argument(
        "--list-categories", action="store_true",
        help="List the known expensive-test categories and exit.",
    )
    parser.add_argument(
        "--list-tests", action="store_true",
        help="List the discovered test files and exit.",
    )
    return parser


def _list_suites() -> int:
    print("Named test suites:")
    print()
    width = max(len(name) for name in TEST_SUITES) if TEST_SUITES else 0
    for name, selectors in sorted(TEST_SUITES.items()):
        if name == "all":
            print(f"  {name:<{width}}  all discovered tests (expensive tests still gated)")
            continue
        print(f"  {name:<{width}}  {len(selectors)} module(s)")
    return 0


def _list_categories() -> int:
    print("Known expensive-test categories:")
    print()
    width = max(len(c) for c in KNOWN_CATEGORIES) if KNOWN_CATEGORIES else 0
    for name, desc in sorted(KNOWN_CATEGORIES.items()):
        env = category_env_var(name)
        print(f"  {name:<{width}}  {desc}")
        print(f"  {'':<{width}}    enable: {env}=1  (or --expensive {name})")
    print()
    print(f"Or set {EXPENSIVE_ENV_VAR}=1 (--expensive all) to enable everything.")
    return 0


def _list_tests() -> int:
    test_dir = _REPO_ROOT / "tests"
    print("Discovered test files:")
    for test_file in sorted(test_dir.rglob("test_*.py")):
        rel_path = test_file.relative_to(test_dir)
        print(f"  {rel_path}")
    return 0


def _apply_expensive_flags(categories: list[str]) -> list[str]:
    """Set the env vars that gate expensive tests. Returns the categories enabled."""
    enabled: list[str] = []
    for raw in categories:
        cat = raw.strip().lower()
        if not cat:
            continue
        if cat == "all":
            os.environ[EXPENSIVE_ENV_VAR] = "1"
            enabled.append("all")
            continue
        os.environ[category_env_var(cat)] = "1"
        enabled.append(cat)
    return enabled


def _requested_prereq_categories(expensive: list[str]) -> list[str]:
    categories: list[str] = []
    for raw in expensive:
        cat = raw.strip().lower()
        if not cat:
            continue
        if cat == "all":
            categories.extend(KNOWN_CATEGORIES)
            continue
        categories.append(cat)
    if not categories:
        categories.extend(KNOWN_CATEGORIES)
    return sorted(set(categories))


def _check_prereqs(categories: list[str]) -> int:
    checks = {
        "live_proxmox": _check_live_proxmox_prereqs,
    }
    unknown = [cat for cat in categories if cat not in checks]
    failures: list[str] = []
    print("Prerequisite checks:")
    for category in categories:
        check = checks.get(category)
        if check is None:
            continue
        errors = check()
        if errors:
            print(f"  ✗ {category}")
            for error in errors:
                print(f"    - {error}")
            failures.extend(f"{category}: {error}" for error in errors)
        else:
            print(f"  ✓ {category}")
    for category in unknown:
        print(f"  - {category}: no prerequisite checker registered")
    if failures:
        return 2
    return 0


def _check_live_proxmox_prereqs() -> list[str]:
    from tests.test_proxmox_live import check_live_proxmox_prereqs

    return check_live_proxmox_prereqs()


def _test_modules() -> list[str]:
    """Return every test module's dotted name without importing it."""
    return [".".join(path.relative_to(_REPO_ROOT).with_suffix("").parts)
            for path in sorted((_REPO_ROOT / "tests").rglob("test_*.py")) if path.is_file()]


def _unknown_suite_message(name: str) -> str:
    """Point from a guessed area to the modules that cover it."""
    message = f"unknown suite {name!r} (choose from {', '.join(sorted(TEST_SUITES))})"
    word = name.casefold()
    matches = [module for module in _test_modules() if word and word in module.casefold()]
    if matches:
        owners = sorted(suite for suite in TEST_SUITE_PATTERNS if set(matches) & set(TEST_SUITES[suite]))
        message += (f". {len(matches)} test modules match '*{name}*' "
                    f"in {', '.join(owners) or 'no suite'}. Select them with TEST='*{name}*' in make "
                    f"or '*{name}*' here")
    return message


def _expand_selectors(selectors: list[str]) -> list[str]:
    """Replace each pattern with the test modules it matches."""
    expanded: list[str] = []
    for selector in selectors:
        if not any(character in selector for character in "*?["):
            expanded.append(selector)
            continue
        pattern = re.sub(r"\.py$", "", selector, flags=re.IGNORECASE).replace("/", ".").replace("\\", ".").casefold()
        matches = [module for module in _test_modules()
                   if fnmatchcase(module.casefold(), pattern)
                   or fnmatchcase(module.rpartition(".")[2].casefold(), pattern)]
        if not matches:
            raise RuntimeError(f"No test module matches {selector!r}")
        expanded.extend(matches)
    return list(dict.fromkeys(expanded))


def _resolve_selector(loader: unittest.TestLoader, selector: str):
    """Resolve a single selector to a test suite.

    Accepted forms:
      * file stem:           "test_proxmox_manage" or "test_proxmox_manage.py"
      * dotted module:       "tests.test_proxmox_manage"
      * dotted test id:      "tests.test_proxmox_manage.TestHealthCheck.test_x"
      * bare class/method:   tries "tests.<selector>" as a fallback
    """
    candidates: list[str] = []
    s = selector
    if s.lower().endswith(".py"):
        s = s[:-3]
    s = s.replace("/", ".").replace("\\", ".")

    if s.startswith("tests."):
        candidates.append(s)
    else:
        # Try direct module under tests/ (file stem like "test_foo").
        test_dir = _REPO_ROOT / "tests"
        matches = sorted(
            (path for path in test_dir.rglob("test_*.py") if path.stem.casefold() == s.casefold()),
            key=lambda path: (len(path.relative_to(test_dir).parts), path.as_posix()),
        )
        for match in matches:
            rel = match.relative_to(test_dir).with_suffix("")
            candidates.append("tests." + str(rel).replace(os.sep, "."))
        # Also try the selector as-is, in case it's a class.method.
        candidates.append(f"tests.{s}")
        candidates.append(s)

    last_error: Exception | str | None = None
    for name in candidates:
        try:
            previous_errors = len(loader.errors)
            suite = loader.loadTestsFromName(name)
            if len(loader.errors) > previous_errors:
                # unittest returns a failing placeholder instead of raising on
                # many lookup errors. Try the next candidate without retaining
                # those errors in the loader used for the final selection.
                last_error = loader.errors[-1].strip()
                del loader.errors[previous_errors:]
                continue
            if suite.countTestCases() == 0:
                last_error = f"{name!r} contains no test cases"
                continue
            return suite
        except (ImportError, AttributeError) as exc:
            last_error = exc
            continue
    raise RuntimeError(
        f"Could not resolve test selector {selector!r}. Tried: {candidates}. "
        f"Last error: {last_error}"
    )


def _iter_test_cases(test):
    """Yield individual test cases from a possibly nested unittest suite."""
    if isinstance(test, unittest.TestSuite):
        for child in test:
            yield from _iter_test_cases(child)
        return
    yield test


def _build_suite(
    loader: unittest.TestLoader,
    selectors: list[str],
    suites: list[str],
) -> unittest.TestSuite:
    if "all" in suites:
        return loader.discover("tests", pattern="test_*.py")
    if not selectors and not suites:
        return loader.discover("tests", pattern="test_*.py")
    suite = unittest.TestSuite()
    seen_test_ids: set[str] = set()

    def add_selector(selector: str) -> None:
        for test in _iter_test_cases(_resolve_selector(loader, selector)):
            test_id = test.id()
            if test_id in seen_test_ids:
                continue
            suite.addTest(test)
            seen_test_ids.add(test_id)

    for suite_name in suites:
        for selector in TEST_SUITES[suite_name]:
            add_selector(selector)
    for sel in selectors:
        add_selector(sel)
    return suite


class TimedTextTestResult(unittest.TextTestResult):
    """Text test result that records per-test durations."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.test_durations: list[tuple[float, str]] = []
        self._test_started_at = 0.0
        self._run_started_at = 0.0
        self.total_duration = 0.0

    def startTestRun(self) -> None:
        self._run_started_at = time.perf_counter()
        super().startTestRun()

    def stopTestRun(self) -> None:
        self.total_duration = time.perf_counter() - self._run_started_at
        super().stopTestRun()

    def startTest(self, test) -> None:
        self._test_started_at = time.perf_counter()
        super().startTest(test)

    def stopTest(self, test) -> None:
        elapsed = time.perf_counter() - self._test_started_at
        self.test_durations.append((elapsed, test.id()))
        super().stopTest(test)

    def printErrorList(self, flavour, errors) -> None:
        super().printErrorList(
            flavour, [(test, redact_diagnostic_text(report)) for test, report in errors],
        )


def _print_durations(result: unittest.TestResult, count: int) -> None:
    if count <= 0:
        return
    durations = getattr(result, "test_durations", [])
    if not durations:
        return
    print()
    print(f"Total test time: {sum(elapsed for elapsed, _ in durations):.3f}s")
    if result.total_duration:
        overhead = max(0.0, result.total_duration - sum(elapsed for elapsed, _ in durations))
        print(f"Suite elapsed time: {result.total_duration:.3f}s ({overhead:.3f}s outside test cases)")
    modules: dict[str, tuple[float, int]] = {}
    for elapsed, test_id in durations:
        module = test_id.rsplit(".", 2)[0]
        total, tests = modules.get(module, (0.0, 0))
        modules[module] = (total + elapsed, tests + 1)
    print(f"Slowest {min(count, len(modules))} modules:")
    for module, (elapsed, tests) in sorted(modules.items(), key=lambda item: (-item[1][0], item[0]))[:count]:
        print(f"  {elapsed:8.3f}s  {tests:5d} tests  {module}")
    print(f"Slowest {min(count, len(durations))} tests:")
    for elapsed, test_id in sorted(durations, reverse=True)[:count]:
        print(f"  {elapsed:8.3f}s  {test_id}")


def _write_timings(path: Path, result: TimedTextTestResult) -> None:
    """Export measurements without captured output, tracebacks or host details."""
    case_seconds = sum(elapsed for elapsed, _ in result.test_durations)
    report = {
        "schema_version": 1,
        "tests_run": result.testsRun,
        "skipped": len(result.skipped),
        "failures": len(result.failures),
        "errors": len(result.errors),
        "expected_failures": len(result.expectedFailures),
        "unexpected_successes": len(result.unexpectedSuccesses),
        "successful": result.wasSuccessful(),
        "suite_seconds": result.total_duration,
        "test_case_seconds": case_seconds,
        "outside_test_case_seconds": max(0.0, result.total_duration - case_seconds),
        "tests": [{"id": test_id, "seconds": elapsed} for elapsed, test_id in result.test_durations],
    }
    path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


class _TestOutput(TextIOBase):
    """Discard quiet output, or retain a bounded tail when explicitly requested."""

    def __init__(self, limit: int = 0) -> None:
        super().__init__()
        self._limit = limit
        self._chunks: deque[str] = deque()
        self._head_offset = 0
        self._size = 0
        self._omitted = 0
        self._lock = threading.Lock()

    def writable(self) -> bool:
        if self.closed:
            raise ValueError("I/O operation on closed file")
        return True

    def write(self, text: str) -> int:
        if self.closed:
            raise ValueError("I/O operation on closed file")
        if not isinstance(text, str):
            raise TypeError("string argument expected")
        length = len(text)
        if not length or not self._limit:
            return length
        with self._lock:
            if length >= self._limit:
                self._omitted += self._size + length - self._limit
                self._chunks.clear()
                self._chunks.append(text[-self._limit:])
                self._head_offset = 0
                self._size = self._limit
            else:
                self._chunks.append(text)
                self._size += length
                while self._size > self._limit:
                    available = len(self._chunks[0]) - self._head_offset
                    excess = min(available, self._size - self._limit)
                    self._size -= excess
                    self._omitted += excess
                    if excess == available:
                        self._chunks.popleft()
                        self._head_offset = 0
                    else:
                        # Advancing into a large chunk must not copy its tail
                        # again for every subsequent small write.
                        self._head_offset += excess
        return length

    def getvalue(self) -> str:
        with self._lock:
            notice = f"[Earlier test output omitted: {self._omitted} characters]\n" if self._omitted else ""
            chunks = iter(self._chunks)
            return notice + next(chunks, "")[self._head_offset:] + "".join(chunks)


# These lead back to the account's settings, logins and interactive SSH session
# even when HOME changes.
_ACCOUNT_VARIABLES = ("BASALTWATER_WORKSPACE", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "GEMINI_HOME", "GH_CONFIG_DIR",
                      "GH_TOKEN", "GITHUB_TOKEN", "NVM_DIR", "SSH_CLIENT", "SSH_CONNECTION",
                      "SSH_ORIGINAL_COMMAND", "SSH_TTY", "T3CODE_HOME", "XDG_CACHE_HOME", "XDG_CONFIG_HOME",
                      "XDG_DATA_HOME", "XDG_STATE_HOME")


@contextmanager
def _private_account():
    """Give the run its own home and locks, and remove both when it ends."""
    with tempfile.TemporaryDirectory(prefix="basaltwater-tests-", ignore_cleanup_errors=True) as root:
        home = Path(root) / "home"
        home.mkdir(mode=0o700)
        # Git refuses a checkout owned by another account, as in the CI container.
        (home / ".gitconfig").write_text(f"[safe]\n\tdirectory = {json.dumps(str(_REPO_ROOT), ensure_ascii=False)}\n", encoding="utf-8")
        # Only locks move. Some tests need the ownership and mode of the system's temporary folder.
        with patch.dict(os.environ, {"HOME": str(home)}), \
                patch("lib.concurrency.tempfile", SimpleNamespace(gettempdir=lambda: root)):
            for name in _ACCOUNT_VARIABLES:
                os.environ.pop(name, None)
            # Workers share this home. A group-writable folder left by one module
            # would fail the ownership checks of another.
            previous_umask = os.umask(0o022)
            try:
                yield
            finally:
                os.umask(previous_umask)


def _failed_selectors(result: unittest.TestResult) -> list[str]:
    """Name failed tests in the form this runner accepts."""
    selectors = []
    for entry in [*result.failures, *result.errors]:
        test = entry[0] if isinstance(entry, tuple) else entry
        name = test if isinstance(test, str) else test.id()
        if name.startswith("unittest.loader."):
            continue
        # Class fixtures read "setUpClass (module.Class)" and subtests "test.id (values)".
        if fixture := re.fullmatch(r"(?:setUp|tearDown)(?:Class|Module) \((.+)\)", name):
            name = fixture[1]
        selectors.append(name.partition(" ")[0])
    return list(dict.fromkeys(selectors))


def _run_captured(suite: unittest.TestSuite, show_output: bool) -> tuple[TimedTextTestResult, str, str]:
    """Return the result, its failure report and any requested test output."""
    # A character bound also bounds Unicode storage (at most four bytes
    # per character); no temporary filesystem or warm cache is required.
    test_output = _TestOutput(256 * 1024 if show_output else 0)
    result_output = StringIO()
    old_stdout, old_stderr = sys.stdout, sys.stderr
    sys.stdout = test_output
    sys.stderr = test_output
    try:
        runner = unittest.TextTestRunner(stream=result_output, verbosity=0, resultclass=TimedTextTestResult)
        result = runner.run(suite)
    finally:
        sys.stdout = old_stdout
        sys.stderr = old_stderr
    if result.wasSuccessful():
        return result, "", ""
    return result, result_output.getvalue(), test_output.getvalue()


def _print_failures(report: str, captured: str) -> None:
    sys.stdout.write(report)
    if captured:
        sys.stdout.write("\nCaptured test output:\n")
        sys.stdout.write(redact_diagnostic_text(captured))


# Workers inherit these when they fork. Results return as plain data, so
# failed tests travel as their ids.
_WORKER_SUITES: list[unittest.TestSuite] = []
_RESULT_LISTS = ("skipped", "failures", "errors", "expectedFailures", "unexpectedSuccesses")


def _suite_weight(suite: unittest.TestSuite) -> tuple[int, int]:
    """Heuristic for longest-first worker scheduling without extra I/O per test."""
    count = suite.countTestCases()
    first = next(_iter_test_cases(suite), None)
    size = 0
    if first is not None:
        module = sys.modules.get(type(first).__module__)
        module_file = getattr(module, "__file__", None)
        if module_file:
            try:
                size = os.path.getsize(module_file)
            except OSError:
                size = 0
    return (size, count)


def _suites_by_module(suite: unittest.TestSuite) -> list[unittest.TestSuite]:
    """Split a loaded suite without separating tests that share fixtures."""
    modules: dict[str, unittest.TestSuite] = {}
    for test in _iter_test_cases(suite):
        modules.setdefault(type(test).__module__, unittest.TestSuite()).addTest(test)
    return sorted(modules.values(), key=_suite_weight, reverse=True)


def _run_worker_suite(index: int, show_output: bool) -> dict:
    result, report, captured = _run_captured(_WORKER_SUITES[index], show_output)
    # Workers inherit an active measurement but skip the exit hook that saves it.
    if (module := sys.modules.get("coverage")) and (measurement := module.Coverage.current()):
        measurement.save()
    lists = {name: [(entry[0] if isinstance(entry, tuple) else entry).id() for entry in getattr(result, name)]
             for name in _RESULT_LISTS}
    return {"tests_run": result.testsRun, "durations": result.test_durations, "lists": lists,
            "report": report, "captured": captured}


def _run_parallel(suite: unittest.TestSuite, jobs: int, show_output: bool) -> TimedTextTestResult:
    """Run modules from one queue and report each failure as its module ends."""
    from concurrent.futures import ProcessPoolExecutor, as_completed
    from concurrent.futures.process import BrokenProcessPool
    import multiprocessing

    total = TimedTextTestResult(StringIO(), True, 0)
    started = time.perf_counter()
    _WORKER_SUITES[:] = _suites_by_module(suite)
    # Every test module is already imported, as in a run with one process.
    # Importing them between tests could bind another module's active mocks.
    executor = ProcessPoolExecutor(min(jobs, len(_WORKER_SUITES)), mp_context=multiprocessing.get_context("fork"))
    try:
        futures = [executor.submit(_run_worker_suite, index, show_output) for index in range(len(_WORKER_SUITES))]
        for future in as_completed(futures):
            try:
                outcome = future.result()
            except BrokenProcessPool as exc:
                raise RuntimeError("A test worker exited early. Rerun with --jobs 1 to find the module") from exc
            total.testsRun += outcome["tests_run"]
            total.test_durations.extend(outcome["durations"])
            for name, ids in outcome["lists"].items():
                getattr(total, name).extend(ids)
            _print_failures(outcome["report"], outcome["captured"])
    finally:
        executor.shutdown(wait=True, cancel_futures=True)
    total.total_duration = time.perf_counter() - started
    return total


_RESOURCE_GUARD_MIN_MODULES = 4


def _parse_jobs_value(raw: object) -> tuple[int, bool]:
    if isinstance(raw, int) and not isinstance(raw, bool):
        if not 1 <= raw <= 32:
            raise ValueError("--jobs must be between 1 and 32")
        return raw, False
    text = str(raw).strip().lower()
    if text == "auto":
        return 0, True
    if text.isdigit():
        value = int(text)
        if 1 <= value <= 32:
            return value, False
    raise ValueError("--jobs must be 'auto' or an integer between 1 and 32")


def _compute_resource_summary() -> dict[str, object] | None:
    try:
        from lib.agent.resources import inspect_compute_summary

        return inspect_compute_summary()
    except (ImportError, OSError, RuntimeError, ValueError):
        return None


def _resolve_effective_jobs(
    requested: int,
    *,
    auto: bool,
    force: bool,
    module_count: int,
) -> int:
    if not auto and requested <= 1:
        return 1
    summary = _compute_resource_summary()
    recommended = (
        int(summary["recommended_parallel_jobs"])
        if isinstance(summary, dict) and isinstance(summary.get("recommended_parallel_jobs"), int)
        else 1
    )
    detail = (
        str(summary["summary_line"])
        if isinstance(summary, dict) and isinstance(summary.get("summary_line"), str)
        else "constrained host"
    )
    if auto:
        return max(1, min(recommended, module_count or 1))
    if not force and module_count >= _RESOURCE_GUARD_MIN_MODULES and requested > recommended:
        print(
            f"Note: Reducing --jobs from {requested} to {recommended} for this environment "
            f"({detail}). Pass --force-jobs to override.",
            file=sys.stderr,
        )
        return recommended
    return requested


def _run_selected(args: argparse.Namespace) -> TimedTextTestResult | int:
    """Load and run the selection. An exit status means that no result exists."""
    loader = unittest.TestLoader()
    try:
        suite = _build_suite(loader, _expand_selectors(args.selectors), args.suite)
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if suite.countTestCases() == 0:
        print("Error: No tests selected", file=sys.stderr)
        return 2

    if args.verbose:
        return unittest.TextTestRunner(verbosity=2, resultclass=TimedTextTestResult).run(suite)
    module_count = len({type(test).__module__ for test in _iter_test_cases(suite)})
    effective_jobs = _resolve_effective_jobs(
        args.jobs_count,
        auto=args.jobs_auto,
        force=args.force_jobs,
        module_count=module_count,
    )
    if effective_jobs > 1:
        try:
            return _run_parallel(suite, effective_jobs, args.show_output)
        except RuntimeError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
    result, report, captured = _run_captured(suite, args.show_output)
    _print_failures(report, captured)
    return result


def main(argv: list[str] | None = None) -> int:
    enable_cached_argparse_gettext()
    parser = _build_parser()
    args = parser.parse_args(argv)
    for name in args.suite:
        if name not in TEST_SUITES:
            parser.error(_unknown_suite_message(name))
    try:
        args.jobs_count, args.jobs_auto = _parse_jobs_value(args.jobs)
    except ValueError as exc:
        parser.error(str(exc))
    if (args.jobs_auto or args.jobs_count > 1) and (args.verbose or args.expensive):
        parser.error("--jobs cannot be combined with --verbose or --expensive")

    if args.list_suites:
        return _list_suites()
    if args.list_categories:
        return _list_categories()
    if args.list_tests:
        return _list_tests()

    timings_path = None
    if args.timings_json is not None:
        try:
            validate_filesystem_path(args.timings_json)
            timings_path = Path(args.timings_json).absolute()
            validate_filesystem_path(str(timings_path), check_writable=True)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

    enabled = _apply_expensive_flags(args.expensive)
    if enabled:
        print(f"Expensive categories enabled: {', '.join(enabled)}")

    if args.check_prereqs:
        return _check_prereqs(_requested_prereq_categories(args.expensive))

    if not args.verbose:
        os.environ.setdefault("BASALTWATER_TEST", "1")

    os.chdir(_REPO_ROOT)

    # Live tests need the account's saved hosts and keys.
    with nullcontext() if args.expensive else _private_account():
        result = _run_selected(args)
    if isinstance(result, int):
        return result

    _print_durations(result, args.durations)
    if timings_path is not None:
        try:
            _write_timings(timings_path, result)
        except OSError as exc:
            print(f"Error writing timings: {exc}", file=sys.stderr)
            return 2

    print()
    skipped = len(result.skipped)
    if result.wasSuccessful():
        msg = f"✓ All tests passed ({result.testsRun} run"
        if skipped:
            msg += f", {skipped} skipped"
        msg += ")"
        print(msg)
        return 0
    print(
        f"✗ Tests failed: {len(result.failures)} failures, "
        f"{len(result.errors)} errors, {skipped} skipped"
    )
    if failed := _failed_selectors(result):
        shown = failed[:5]
        label = "Rerun" if len(failed) == len(shown) else f"Rerun the first {len(shown)} of {len(failed)}"
        print(f"{label}: python3 run_tests.py {' '.join(shown)}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
