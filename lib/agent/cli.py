"""Local agentic coding tool diagnostics and lifecycle management."""

from __future__ import annotations

import argparse
import fcntl
import importlib
import json
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Iterator, Optional

from lib.cli_parser import LazySubParsersAction
from lib.lazy_imports import lazy_names
from lib.tool_results import add_json_option, exception_issue, exit_status, failure, from_report, success, write_result
from lib.types import BYTES_PER_GB, BYTES_PER_MB, JSONDict, StrList

if TYPE_CHECKING:
    from lib import user_paths
    from lib.antigravity import DISABLE_AUTO_UPDATE
    from lib.antigravity_auth_sources import (
        describe_antigravity_auth_source,
        inspect_antigravity_auth_sources,
    )
    from lib.atomic_io import parse_json, write_json_atomic
    from lib.browser_registration import browser_registrations
    from lib.claude_auth_sources import describe_claude_auth_source, inspect_claude_auth_sources
    from lib.agent.containers import inspect_container_storage
    from lib.agent.probe import AGENT_SYSTEM_PATH as _UPDATE_SYSTEM_PATH
    from lib.agent.probe import run_check as _run_check, tool_path as _tool_path, tool_version as _tool_version
    from lib.agent.skill_bundles import browser_workflow_skills as _browser_workflow_skills
    from lib.agent.resources import (
        inspect_service_memory,
        inspect_workload_limits,
        sanitize_t3_resources,
        summarize_workload_limits,
    )
    from lib.disk_utils import filesystem_usage_percent
    from lib.maintenance_defaults import DEFAULT_SETUP_TMPDIR
    from lib.vendor_installer import POLICIES, download_installer
    from lib.agent.maintenance import (
        DEFAULT_HOLD_HOURS,
        MAX_HOLD_HOURS,
        inspect_agent_maintenance,
    )
    from lib.agent.auth import AGENT_AUTH_STATUS_TOOLS, AGENT_AUTH_TOOLS
    from lib.agent.storage_inventory import inspect_host_storage as _agent_storage_inventory
    from lib.agent.storage import (
        cleanup_codex_standalone_releases,
        codex_package_for_executable,
        codex_update_supported,
        prune_codex_update_backups,
    )
    from lib.agent.credentials import (
        codex_auth_is_healthy,
        codex_auth_warning,
        inspect_codex_auth_file,
        inspect_opencode_auth_file,
        inspect_opencode_database,
        opencode_auth_summary,
    )
    from lib.ssh_utils import build_ssh_command, shell_join, ssh_batch_mode
    from lib.systemd_timers import format_timer_next_trigger
    from lib.t3code_connect import T3_CONNECT_PROBE_SECONDS
    from lib.t3code_readiness import T3_STARTUP_WAIT_SECONDS as _T3_STARTUP_WAIT_SECONDS
    from lib.t3code_readiness import inspect_t3code, repair_t3code, t3_readiness_expected as _t3_readiness_expected
    from lib.t3code_state import T3_USER_UNIT_RELATIVE
    from lib.validation import validate_filesystem_path, validate_package_name
    from lib.validators import validate_host, validate_username
    from lib.remote_utils import CommandTimeoutError, run as run_command
    from lib.node_toolchain import SUPPORTED_NODE_RANGE, is_supported_node

_LAZY_IMPORTS: dict[str, tuple[str, str | None]] = {
    "user_paths": ("lib.user_paths", None),
    "DISABLE_AUTO_UPDATE": ("lib.antigravity", "DISABLE_AUTO_UPDATE"),
    "describe_antigravity_auth_source": ("lib.antigravity_auth_sources", "describe_antigravity_auth_source"),
    "inspect_antigravity_auth_sources": ("lib.antigravity_auth_sources", "inspect_antigravity_auth_sources"),
    "parse_json": ("lib.atomic_io", "parse_json"),
    "write_json_atomic": ("lib.atomic_io", "write_json_atomic"),
    "browser_registrations": ("lib.browser_registration", "browser_registrations"),
    "describe_claude_auth_source": ("lib.claude_auth_sources", "describe_claude_auth_source"),
    "inspect_claude_auth_sources": ("lib.claude_auth_sources", "inspect_claude_auth_sources"),
    "inspect_container_storage": ("lib.agent.containers", "inspect_container_storage"),
    "_UPDATE_SYSTEM_PATH": ("lib.agent.probe", "AGENT_SYSTEM_PATH"),
    "_run_check": ("lib.agent.probe", "run_check"),
    "_tool_path": ("lib.agent.probe", "tool_path"),
    "_tool_version": ("lib.agent.probe", "tool_version"),
    "_browser_workflow_skills": ("lib.agent.skill_bundles", "browser_workflow_skills"),
    "inspect_service_memory": ("lib.agent.resources", "inspect_service_memory"),
    "inspect_workload_limits": ("lib.agent.resources", "inspect_workload_limits"),
    "summarize_workload_limits": ("lib.agent.resources", "summarize_workload_limits"),
    "sanitize_t3_resources": ("lib.agent.resources", "sanitize_t3_resources"),
    "filesystem_usage_percent": ("lib.disk_utils", "filesystem_usage_percent"),
    "DEFAULT_SETUP_TMPDIR": ("lib.maintenance_defaults", "DEFAULT_SETUP_TMPDIR"),
    "POLICIES": ("lib.vendor_installer", "POLICIES"),
    "download_installer": ("lib.vendor_installer", "download_installer"),
    "DEFAULT_HOLD_HOURS": ("lib.agent.maintenance", "DEFAULT_HOLD_HOURS"),
    "MAX_HOLD_HOURS": ("lib.agent.maintenance", "MAX_HOLD_HOURS"),
    "inspect_agent_maintenance": ("lib.agent.maintenance", "inspect_agent_maintenance"),
    "AGENT_AUTH_STATUS_TOOLS": ("lib.agent.auth", "AGENT_AUTH_STATUS_TOOLS"),
    "AGENT_AUTH_TOOLS": ("lib.agent.auth", "AGENT_AUTH_TOOLS"),
    "_agent_storage_inventory": ("lib.agent.storage_inventory", "inspect_host_storage"),
    "cleanup_codex_standalone_releases": ("lib.agent.storage", "cleanup_codex_standalone_releases"),
    "codex_package_for_executable": ("lib.agent.storage", "codex_package_for_executable"),
    "codex_update_supported": ("lib.agent.storage", "codex_update_supported"),
    "prune_codex_update_backups": ("lib.agent.storage", "prune_codex_update_backups"),
    "codex_auth_is_healthy": ("lib.agent.credentials", "codex_auth_is_healthy"),
    "codex_auth_warning": ("lib.agent.credentials", "codex_auth_warning"),
    "inspect_codex_auth_file": ("lib.agent.credentials", "inspect_codex_auth_file"),
    "inspect_opencode_auth_file": ("lib.agent.credentials", "inspect_opencode_auth_file"),
    "inspect_opencode_database": ("lib.agent.credentials", "inspect_opencode_database"),
    "opencode_auth_summary": ("lib.agent.credentials", "opencode_auth_summary"),
    "build_ssh_command": ("lib.ssh_utils", "build_ssh_command"),
    "shell_join": ("lib.ssh_utils", "shell_join"),
    "ssh_batch_mode": ("lib.ssh_utils", "ssh_batch_mode"),
    "format_timer_next_trigger": ("lib.systemd_timers", "format_timer_next_trigger"),
    "T3_CONNECT_PROBE_SECONDS": ("lib.t3code_connect", "T3_CONNECT_PROBE_SECONDS"),
    "_T3_STARTUP_WAIT_SECONDS": ("lib.t3code_readiness", "T3_STARTUP_WAIT_SECONDS"),
    "inspect_t3code": ("lib.t3code_readiness", "inspect_t3code"),
    "repair_t3code": ("lib.t3code_readiness", "repair_t3code"),
    "_t3_readiness_expected": ("lib.t3code_readiness", "t3_readiness_expected"),
    "T3_USER_UNIT_RELATIVE": ("lib.t3code_state", "T3_USER_UNIT_RELATIVE"),
    "validate_filesystem_path": ("lib.validation", "validate_filesystem_path"),
    "validate_package_name": ("lib.validation", "validate_package_name"),
    "validate_host": ("lib.validators", "validate_host"),
    "validate_username": ("lib.validators", "validate_username"),
    "CommandTimeoutError": ("lib.remote_utils", "CommandTimeoutError"),
    "run_command": ("lib.remote_utils", "run"),
    "SUPPORTED_NODE_RANGE": ("lib.node_toolchain", "SUPPORTED_NODE_RANGE"),
    "is_supported_node": ("lib.node_toolchain", "is_supported_node"),
}
__getattr__, _lazy = lazy_names(globals(), _LAZY_IMPORTS)


def _ensure_imports(*names: str) -> None:
    ns = globals()
    for name in names:
        if name not in ns:
            _lazy(name)


AGENT_DOCTOR_CAPABILITIES = ("browser", "development", "host", "t3code")
DEFAULT_DOCTOR_TOOLS = ("gh", "codex", "claude", "opencode")
AGENT_DOCTOR_TOOLS = (*DEFAULT_DOCTOR_TOOLS, "antigravity")
AGENT_UPDATE_TOOLS = ("codex", "claude", "opencode")
DEFAULT_UPDATE_TOOLS = AGENT_UPDATE_TOOLS

_AGENT_STATE_RELATIVE = os.path.join(
    ".local",
    "state",
    "basaltwater",
    "agent-tools.json",
)
_UPDATE_TIMEOUT_SECONDS = 600
_CLAUDE_RELEASE_NAME = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.]+)?")
_BROWSER_MCP_WRAPPER = "/usr/local/bin/basaltwater-playwright-mcp"
_BROWSER_DOCTOR_WRAPPER = "/usr/local/bin/basaltwater-playwright-doctor"
_BROWSER_MCP_CLI = (
    "/opt/basaltwater-playwright/current/node_modules/@playwright/mcp/cli.js"
)
_LEGACY_BROWSER_MCP_CLI = "/opt/basaltwater-playwright/node_modules/@playwright/mcp/cli.js"
_VERSIONED_BROWSER_MCP_CLI = re.compile(
    r"/opt/basaltwater-playwright/releases/[0-9]+\.[0-9]+\.[0-9]+/node_modules/@playwright/mcp/cli\.js"
)
_BROWSER_SMOKE_SCRIPT = "/opt/basaltwater-playwright/browser-smoke.js"
_BROWSER_OUTPUT_MAX_BYTES = 256 * BYTES_PER_MB
_BROWSER_DOCTOR_TIMEOUT_SECONDS = 210
_REMOTE_DOCTOR_TIMEOUT_SECONDS = _BROWSER_DOCTOR_TIMEOUT_SECONDS + 90
_PLAYWRIGHT_BROWSER_AGENT_SKILL_NAMES = frozenset(
    (
        "basaltwater-browser-testing",
        "basaltwater-playwright-testing",
    )
)
_REMOTE_BASALTWATER_PATH = "/opt/basaltwater/basaltwater.py"
_AGENT_HOST_MAINTENANCE_UNITS = (
    "security-monitor",
    "auto-update-apt",
    "cleanup-maintenance",
    "user-cache-maintenance",
    "basaltwater-storage",
    "auto-restart-if-needed",
)
_AGENT_HOST_OPTIONAL_MAINTENANCE_UNITS = (
    "auto-update-blender",
    "auto-update-godot",
    "auto-update-node",
    "auto-update-uv",
    "codex-auth-maintenance",
    "basaltwater-maintenance-agent",
    "basaltwater-web-panel-audit",
    "basaltwater-live-checks",
)
_AGENT_HOST_MIN_RECOMMENDED_MEMORY = 4 * BYTES_PER_GB
_AGENT_HOST_LOW_AVAILABLE_MEMORY = 512 * BYTES_PER_MB
_AGENT_HOST_DISK_WARNING_PERCENT = 80
_AGENT_HOST_DISK_CRITICAL_PERCENT = 90
_AGENT_HOST_DISK_WARNING_FREE = 4 * BYTES_PER_GB
_AGENT_HOST_DISK_CRITICAL_FREE = BYTES_PER_GB
_AGENT_STORAGE_WARNING_BYTES = {
    "npm_cache": 2 * BYTES_PER_GB,
    "yarn_cache": 2 * BYTES_PER_GB,
    # Two Playwright runtimes each keep a current and a previous release. Four
    # different builds of Chromium, its headless shell and Firefox reach about 4 GiB.
    "browser_cache": 5 * BYTES_PER_GB,
    "t3_logs": 512 * BYTES_PER_MB,
    # The installer keeps about three 300 MB releases; much more means pruning stalled.
    "claude_releases": 2 * BYTES_PER_GB,
    # T3 shares one managed runtime; much more than 2 GiB suggests stale or extra copies.
    "antigravity_runtime": 2 * BYTES_PER_GB,
}

_CREDENTIAL_PATHS = {
    "gh": ".config/gh/hosts.yml",
    "codex": ".codex/auth.json",
    "claude": ".claude/.credentials.json",
    "opencode": ".local/share/opencode/auth.json",
}

_UPDATE_ENVIRONMENT_REDIRECTS = {
    "bash_env",
    "cdpath",
    "codex_home",
    "env",
    "gemini_home",
    "git_config_global",
    "nvm_dir",
    "oldpwd",
    "pwd",
    "temp",
    "tmp",
    "tmpdir",
    "xdg_cache_home",
    "xdg_config_home",
    "xdg_data_home",
    "xdg_state_home",
}
_LAZY_AGENT_SUBPARSERS: tuple[tuple[str, str, str, str], ...] = (
    ("diagnostics", "Collect bounded, redacted local service evidence as JSON",
     "lib.agent.diagnostics", "add_diagnostics_parser"),
    ("privilege", "Request a privileged operation for browser approval",
     "lib.privilege_client", "add_privilege_parser"),
    ("secrets", "Find, save and use stored secrets, asking the owner where needed",
     "lib.secret_client", "add_secrets_parser"),
    ("backups", "Find and restore backed up files without sudo",
     "lib.agent.backups", "add_backups_parser"),
    ("software", "Request an approved software addition or synchronize a saved host",
     "lib.agent.software", "add_software_parser"),
    ("skills", "Update this account's installed Basaltwater skills",
     "lib.agent.skill_refresh", "add_skills_parser"),
    ("manifest", "Show tools, workspace conventions and declared deployment mappings",
     "lib.agent.environment", "add_manifest_parser"),
    ("context", "Concise host features and help routes for new agent threads (no Git required)",
     "lib.agent.discovery", "add_context_parser"),
    ("browser", "Check native T3 preview or manage a Playwright engine",
     "lib.agent.browser", "add_browser_parser"),
    ("test-instance", "Run a disposable loopback browser-test service",
     "lib.browser_test_instance", "add_test_instance_parser"),
    ("deployment-receipt", "Run and verify a project deployment",
     "lib.deployment_receipt", "add_deployment_receipt_parser"),
    ("visuals", "Check project rendering, compare PNG/PFM images or capture Git revisions",
     "lib.agent.visuals", "add_visuals_parser"),
    ("blender", "Check Blender rendering with private evidence",
     "lib.agent.blender", "add_blender_parser"),
    ("models", "Learn cost-aware subagent choices per project",
     "lib.agent.models", "add_models_parser"),
    ("inbox", "Durable messages and cooperative wake for local agents",
     "lib.agent.inbox", "add_inbox_parser"),
    ("maintenance-agent", "Configure the installed host maintenance supervisor",
     "lib.maintenance_agent", "add_maintenance_agent_parser"),
    ("tasks", "Manage persistent prompt tasks, goals and their worker",
     "lib.agent.tasks_cli", "add_tasks_parser"),
    ("memory", "Private project notes, todos and secret-file references",
     "lib.agent.memory_cli", "add_memory_parser"),
    ("containers", "Read-only local container storage and SDK headroom",
     "lib.agent.containers", "add_containers_parser"),
    ("graphics", "Opt-in native graphics context diagnostics",
     "lib.agent.graphics", "add_graphics_parser"),
    ("storage", "Inspect storage and preview or apply bounded cache/generated-output cleanup",
     "lib.agent.storage_inventory", "add_storage_parser"),
    ("reservations", "Advisory workstation resource reservations",
     "lib.agent.reservations", "add_reservations_parser"),
)


def _subparser_loader(module_name: str, builder_name: str):
    def _load(proxy) -> None:
        getattr(importlib.import_module(module_name), builder_name)(proxy)
    return _load


def _add_agent_auth_parser(subparsers) -> None:
    _ensure_imports("AGENT_AUTH_TOOLS", "AGENT_AUTH_STATUS_TOOLS")
    auth = subparsers.add_parser(
        "auth",
        help="Rotate or inspect credentials on an agent VM",
    )
    auth_commands = auth.add_subparsers(
        dest="agent_auth_command",
        help="Credential operations",
    )
    auth_set = auth_commands.add_parser(
        "set",
        help="Atomically replace one target credential",
    )
    auth_set.add_argument("agent_auth_host", metavar="HOST")
    auth_set.add_argument("agent_auth_username", metavar="USER")
    auth_set.add_argument(
        "--tool",
        dest="agent_auth_tool",
        required=True,
        choices=AGENT_AUTH_TOOLS,
        help="Credential to replace",
    )
    auth_source = auth_set.add_mutually_exclusive_group()
    auth_source.add_argument(
        "--file",
        dest="agent_auth_file",
        metavar="PATH",
        help="Controller-local credential file",
    )
    auth_source.add_argument(
        "--interactive",
        dest="agent_auth_interactive",
        action="store_true",
        help="Choose the source interactively",
    )
    auth_set.add_argument(
        "--git-host",
        default="github.com",
        metavar="HOST",
        help="GitHub host for gh credentials (default: github.com)",
    )
    auth_set.add_argument("-k", "--key", dest="ssh_key", help="SSH private key path")

    auth_status = auth_commands.add_parser(
        "status",
        help="Show non-secret credential and authentication status",
    )
    auth_status.add_argument("agent_auth_host", metavar="HOST")
    auth_status.add_argument("agent_auth_username", metavar="USER")
    auth_status.add_argument(
        "--tool",
        dest="agent_auth_tools",
        action="append",
        choices=AGENT_AUTH_STATUS_TOOLS,
        help="Tool to inspect; repeat as needed",
    )
    auth_status.add_argument(
        "--git-host",
        default="github.com",
        metavar="HOST",
        help="GitHub host to check with gh (default: github.com)",
    )
    auth_status.add_argument("--json", action="store_true", help="Output JSON")
    auth_status.add_argument("-k", "--key", dest="ssh_key", help="SSH private key path")

    from lib.agent.login import add_login_parser

    add_login_parser(auth_commands)


def _add_agent_maintenance_parser(subparsers) -> None:
    _ensure_imports("DEFAULT_HOLD_HOURS", "MAX_HOLD_HOURS")
    maintenance = subparsers.add_parser(
        "maintenance",
        help="Hold or release disruptive host maintenance during agent work",
    )
    maintenance_commands = maintenance.add_subparsers(
        dest="agent_maintenance_command",
        help="Maintenance hold operations",
    )
    for action in ("hold", "status", "release"):
        action_parser = maintenance_commands.add_parser(
            action,
            help={
                "hold": "Create or renew a bounded automatic-restart hold",
                "status": "Show the current automatic-restart hold",
                "release": "Release the automatic-restart hold",
            }[action],
        )
        action_parser.add_argument(
            "agent_maintenance_host",
            nargs="?",
            metavar="HOST",
            help="Remote agent VM; omit HOST and USER for a local operation",
        )
        action_parser.add_argument(
            "agent_maintenance_username",
            nargs="?",
            metavar="USER",
            help="Remote agent VM user",
        )
        if action == "hold":
            action_parser.add_argument(
                "--hours",
                type=int,
                default=DEFAULT_HOLD_HOURS,
                metavar="N",
                help=(
                    f"Hold duration from 1 to {MAX_HOLD_HOURS} hours "
                    f"(default: {DEFAULT_HOLD_HOURS})"
                ),
            )
        action_parser.add_argument("--json", action="store_true")
        action_parser.add_argument(
            "-k",
            "--key",
            dest="ssh_key",
            help="SSH private key path",
        )


def add_agent_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Add local agent-tool management commands."""
    parser = subparsers.add_parser(
        "agent",
        help="Inspect local agentic coding tools",
    )
    commands = parser.add_subparsers(
        dest="agent_command", help="Agent commands", action=LazySubParsersAction,
    )
    for name, help_text, module_name, builder_name in _LAZY_AGENT_SUBPARSERS:
        commands.add_parser(name, help=help_text, _loader=_subparser_loader(module_name, builder_name))
    resources = commands.add_parser("resources", help="Read-only affinity, cgroup limits and pressure on Linux")
    add_json_option(resources, default=True)
    doctor = commands.add_parser(
        "doctor",
        help="Check installed agent tools and local credential files",
        description="Inventory installed clients by default. Use --tool to require specific clients.",
    )
    doctor.add_argument(
        "agent_doctor_host",
        nargs="?",
        metavar="HOST",
        help="Remote agent VM to inspect; omit HOST and USER for a local check",
    )
    doctor.add_argument(
        "agent_doctor_username",
        nargs="?",
        metavar="USER",
        help="Remote agent VM user",
    )
    doctor.add_argument(
        "--tool",
        dest="agent_doctor_tools",
        action="append",
        choices=AGENT_DOCTOR_TOOLS,
        help="Tool to require; repeat as needed",
    )
    capability_selection = doctor.add_mutually_exclusive_group()
    capability_selection.add_argument(
        "--capability",
        dest="agent_doctor_capabilities",
        action="append",
        choices=AGENT_DOCTOR_CAPABILITIES,
        help="Provisioned agent capability to verify; repeat as needed",
    )
    capability_selection.add_argument(
        "--all-capabilities",
        action="store_true",
        help=(
            "Check every provisioned capability and inventory default tools; "
            "use --tool to require specific tools"
        ),
    )
    doctor.add_argument(
        "--json",
        action="store_true",
        help="Output machine-readable JSON",
    )
    doctor.add_argument(
        "--fix",
        action="store_true",
        help="Apply safe T3 Code/Git repairs while checking readiness",
    )
    doctor.add_argument(
        "--wait-for-t3-startup",
        action="store_true",
        help="Wait up to 30 minutes for T3 Code service and endpoint readiness",
    )
    doctor.add_argument(
        "--t3-connect",
        action="store_true",
        help="Check T3 Connect enrollment and relay reachability; includes T3 Code checks",
    )
    doctor_history = doctor.add_mutually_exclusive_group()
    doctor_history.add_argument(
        "--record",
        action="store_true",
        help="Privately record the redacted result for later comparison",
    )
    doctor_history.add_argument(
        "--last-record",
        action="store_true",
        help="Show the last recorded readiness result without running checks",
    )
    doctor.add_argument("-k", "--key", dest="ssh_key", help="SSH private key path")
    doctor.add_argument("--container-storage", action="store_true",
                        help="Opt in to bounded local Podman/Docker storage probes; includes host checks")
    update = commands.add_parser(
        "update",
        help="Deliberately update user-installed terminal agents",
    )
    update.add_argument(
        "agent_update_host",
        nargs="?",
        metavar="HOST",
        help="Remote agent VM to update; omit HOST and USER for a local update",
    )
    update.add_argument(
        "agent_update_username",
        nargs="?",
        metavar="USER",
        help="Remote agent VM user",
    )
    update.add_argument(
        "--tool",
        dest="agent_update_tools",
        action="append",
        choices=AGENT_UPDATE_TOOLS,
        help="Tool to update; repeat as needed (default: all terminal agents)",
    )
    update.add_argument(
        "--dry-run",
        action="store_true",
        help="Show the selected update mechanisms without changing tools",
    )
    update.add_argument(
        "--json",
        action="store_true",
        help="Output machine-readable JSON",
    )
    update.add_argument(
        "--tools-only-readiness",
        action="store_true",
        help=(
            "After updating, gate success on selected terminal tools while still "
            "recording host and T3 readiness"
        ),
    )
    update.add_argument("-k", "--key", dest="ssh_key", help="SSH private key path")
    commands.add_parser(
        "auth",
        help="Rotate or inspect credentials on an agent VM",
        _loader=_add_agent_auth_parser,
    )
    web = commands.add_parser(
        "web",
        help="Pair with a remote agent web interface",
    )
    web_commands = web.add_subparsers(
        dest="agent_web_command",
        help="Web interface operations",
    )
    web_pair = web_commands.add_parser(
        "pair",
        help="Print a fresh T3 Code pairing URL from a remote VM",
    )
    web_pair.add_argument("agent_web_host", metavar="HOST")
    web_pair.add_argument("agent_web_username", metavar="USER")
    web_pair.add_argument("-k", "--key", dest="ssh_key", help="SSH private key path")
    workspace = commands.add_parser(
        "workspace",
        help="Manage isolated Git worktrees for concurrent agent tasks",
    )
    workspace_commands = workspace.add_subparsers(
        dest="agent_workspace_command",
        help="Workspace operations",
    )
    workspace_create = workspace_commands.add_parser(
        "create",
        help="Create an isolated worktree and agent task branch",
    )
    workspace_create.add_argument("repository", metavar="REPOSITORY")
    workspace_create.add_argument("task", metavar="TASK")
    workspace_create.add_argument("--base", default="HEAD", metavar="REVISION")
    workspace_create.add_argument("--branch", metavar="BRANCH", help="New branch name (default: agent/TASK)")
    workspace_create.add_argument("--root", dest="workspace_root", metavar="PATH")
    workspace_create.add_argument("--json", action="store_true")
    workspace_list = workspace_commands.add_parser(
        "list",
        help="List a repository's registered worktrees",
    )
    workspace_list.add_argument("repository", metavar="REPOSITORY")
    workspace_list.add_argument("--json", action="store_true")
    workspace_status = workspace_commands.add_parser(
        "status",
        help="Show branch, dirty state, and ancestry against the primary checkout",
    )
    workspace_status.add_argument("path", metavar="WORKTREE")
    workspace_status.add_argument("--json", action="store_true")
    workspace_adopt = workspace_commands.add_parser("adopt", help="Register an existing owned feature/task worktree")
    workspace_adopt.add_argument("path", metavar="WORKTREE")
    workspace_adopt.add_argument("--task", metavar="TASK")
    workspace_adopt.add_argument("--root", dest="workspace_root", metavar="PATH")
    workspace_adopt.add_argument("--dry-run", action="store_true", help="Inspect ownership, ancestry, references and ignored files")
    workspace_adopt.add_argument("--json", action="store_true")
    workspace_group = workspace_commands.add_parser("group", help="Find owned task worktrees across related repositories")
    workspace_group.add_argument("task", metavar="TASK")
    workspace_group.add_argument("repositories", nargs="+", metavar="REPOSITORY")
    workspace_group.add_argument("--json", action="store_true")
    workspace_remove = workspace_commands.add_parser(
        "remove",
        help="Remove a clean task worktree after its branch is merged",
    )
    workspace_remove.add_argument("path", metavar="WORKTREE")
    workspace_remove.add_argument("--root", dest="workspace_root", metavar="PATH")
    workspace_remove.add_argument("--dry-run", action="store_true")
    workspace_remove.add_argument("--preserve-ignored", metavar="REVISION",
                                  help="Archive and verify the exact ignored files identified by a removal preview")
    workspace_remove.add_argument("--json", action="store_true")
    commands.add_parser(
        "maintenance",
        help="Hold or release disruptive host maintenance during agent work",
        _loader=_add_agent_maintenance_parser,
    )
    support = commands.add_parser(
        "support-bundle",
        help="Collect a redacted local agent-host support snapshot",
    )
    support.add_argument(
        "--output",
        metavar="PATH",
        help="Write a new private JSON file below the current user's home",
    )
    support.add_argument(
        "--browser-smoke",
        action="store_true",
        help="Also launch the optional Playwright browser smoke test",
    )
    support.add_argument("--container-storage", action="store_true",
                         help="Include aggregate local Podman/Docker storage; no cleanup")
    add_json_option(support, default=True)


def _tool_smoke_test(path: str) -> bool:
    _ensure_imports("DISABLE_AUTO_UPDATE")
    environment = (
        {**os.environ, DISABLE_AUTO_UPDATE: "true"}
        if os.path.basename(path) in {"agy", "antigravity"}
        else None
    )
    try:
        result = subprocess.run(
            [path, "--help"],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
            env=environment,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and bool((result.stdout or result.stderr).strip())


def _validate_update_tools(tools: StrList) -> None:
    _ensure_imports("validate_package_name")
    for tool in dict.fromkeys(tools):
        validate_package_name(tool, name="agent tool")
        if tool not in AGENT_UPDATE_TOOLS:
            raise ValueError(f"Unsupported agent update tool: {tool}")


def _state_path(home: str) -> str:
    _ensure_imports("validate_filesystem_path")
    path = os.path.join(home, _AGENT_STATE_RELATIVE)
    validate_filesystem_path(path, must_exist=False)
    return path


def _load_update_state(path: str) -> JSONDict:
    if not os.path.exists(path):
        return {"schema_version": 1, "tools": {}}
    try:
        with open(path, encoding="utf-8") as file_obj:
            value = json.load(file_obj)
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Cannot read agent update state: {path}") from exc
    if (
        not isinstance(value, dict)
        or value.get("schema_version") != 1
        or not isinstance(value.get("tools"), dict)
    ):
        raise RuntimeError(f"Unsupported agent update state: {path}")
    return value


def _save_update_state(path: str, state: JSONDict) -> None:
    _ensure_imports("write_json_atomic")
    parent = os.path.dirname(path)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    os.chmod(parent, 0o700)
    write_json_atomic(path, state, mode=0o600, sort_keys=True)


def _default_user_managed_update_tools(home: str) -> list[str]:
    """Return installed terminal agents owned by the current agent home."""
    _ensure_imports("_tool_path", "codex_update_supported", "user_paths")
    return [
        tool
        for tool in DEFAULT_UPDATE_TOOLS
        if (path := _tool_path(tool, home)) is not None
        and user_paths.path_within(path, home)
        and (tool != "codex" or codex_update_supported(home, path))
    ]


def _validate_update_identity(home: str) -> pwd.struct_passwd:
    """Require updates to run as the owner of the user-scoped installation."""

    try:
        owner = pwd.getpwuid(os.stat(home).st_uid)
    except (OSError, KeyError) as exc:
        raise RuntimeError(f"Could not determine the owner of agent home: {home}") from exc

    if os.geteuid() != owner.pw_uid:
        try:
            current_user = pwd.getpwuid(os.geteuid()).pw_name
        except KeyError:
            current_user = str(os.geteuid())
        raise RuntimeError(
            f"Agent updates for {home} must run as {owner.pw_name}; "
            f"current user is {current_user}. Use 'sudo -u {owner.pw_name} -H'."
        )
    return owner


def _agent_update_environment(home: str, owner: pwd.struct_passwd) -> dict[str, str]:
    """Build an environment rooted in the account being updated.

    ``sudo -u`` normally preserves the caller's working directory and some
    environment variables. Vendor installers may use those values while
    changing directories, causing an unprivileged account to touch the
    caller's home. Keep useful inherited values such as proxy and agent
    sockets, but remove path/home redirects and replace them with the target
    account's locations.
    """
    _ensure_imports("DEFAULT_SETUP_TMPDIR", "_UPDATE_SYSTEM_PATH")
    environment = os.environ.copy()
    for key in list(environment):
        normalized = key.lower()
        if normalized.startswith("sudo_"):
            environment.pop(key, None)
        elif normalized in _UPDATE_ENVIRONMENT_REDIRECTS:
            environment.pop(key, None)
        elif normalized.startswith(("codex_install", "codex_update", "agy_")) or normalized == "codex_release":
            environment.pop(key, None)
        elif normalized in {
            "npm_config_userconfig",
            "npm_config_prefix",
            "npm_config_cache",
        }:
            environment.pop(key, None)

    environment.update(
        {
            "HOME": home,
            "LOGNAME": owner.pw_name,
            "PATH": os.pathsep.join(
                (
                    os.path.join(home, ".local", "bin"),
                    os.path.join(home, ".opencode", "bin"),
                    _UPDATE_SYSTEM_PATH,
                )
            ),
            "PWD": home,
            "TMPDIR": DEFAULT_SETUP_TMPDIR,
            "USER": owner.pw_name,
            "XDG_CACHE_HOME": os.path.join(home, ".cache"),
            "XDG_CONFIG_HOME": os.path.join(home, ".config"),
            "XDG_DATA_HOME": os.path.join(home, ".local", "share"),
            "XDG_STATE_HOME": os.path.join(home, ".local", "state"),
            "CODEX_HOME": os.path.join(home, ".codex"),
            "NVM_DIR": os.path.join(home, ".nvm"),
            # Setup and scheduled refreshes must never wait for a vendor
            # installer's optional confirmation prompt.
            "CODEX_NON_INTERACTIVE": "1",
            "CI": "1",
            "NONINTERACTIVE": "1",
            "NON_INTERACTIVE": "1",
            "npm_config_yes": "true",
            "NPM_CONFIG_YES": "true",
        }
    )
    return environment


def agent_install_environment(home: str) -> dict[str, str]:
    """Use the same account-scoped environment for first installs and updates."""
    return _agent_update_environment(home, _validate_update_identity(home))


def _backup_executable(tool: str, path: str, home: str) -> str:
    _ensure_imports("codex_package_for_executable", "validate_filesystem_path")
    backup_dir = os.path.join(
        home,
        ".local",
        "state",
        "basaltwater",
        "agent-backups",
    )
    validate_filesystem_path(backup_dir, must_exist=False)
    os.makedirs(backup_dir, mode=0o700, exist_ok=True)
    os.chmod(backup_dir, 0o700)
    package = codex_package_for_executable(home, path) if tool == "codex" else None
    if package is not None:
        from lib.agent.codex_integrity import snapshot

        return snapshot(Path(package), Path(backup_dir))[0]
    backup_path = os.path.join(backup_dir, f"{tool}.previous")
    if tool == "claude" and _claude_native_target(path, home) is not None:
        # The installer writes each release to a new file under versions/ and
        # leaves the old one alone, so share its inode instead of copying it.
        _link_or_copy(os.path.realpath(path), backup_path)
        return backup_path
    descriptor, temporary_path = tempfile.mkstemp(
        dir=backup_dir,
        prefix=f".{tool}-",
    )
    os.close(descriptor)
    try:
        shutil.copy2(os.path.realpath(path), temporary_path)
        with open(temporary_path, "rb") as file_obj:
            os.fsync(file_obj.fileno())
        os.replace(temporary_path, backup_path)
    finally:
        try:
            os.unlink(temporary_path)
        except FileNotFoundError:
            pass
    return backup_path


def _codex_backup_snapshot_root(home: str, backup_path: Optional[str]) -> Optional[str]:
    """Return the validated codex-package-* snapshot root for a backup path."""
    if not backup_path:
        return None
    _ensure_imports("codex_package_for_executable")
    package = codex_package_for_executable(home, backup_path)
    if package is None or backup_path != os.path.join(package, "bin", "codex"):
        return None
    backup_dir = os.path.join(
        home, ".local", "state", "basaltwater", "agent-backups",
    )
    snapshot_root = os.path.dirname(package)
    if (
        os.path.dirname(snapshot_root) != backup_dir
        or not os.path.basename(snapshot_root).startswith("codex-package-")
    ):
        return None
    return snapshot_root


def _release_redundant_codex_backup(
    user_home: str,
    record: JSONDict,
    prior_sha256: Optional[str],
    backup_path: str,
    prior_backup_path: Optional[str],
    current_path: Optional[str],
) -> str:
    """Select the verified prior snapshot. The caller persists it before pruning."""
    from lib.agent.codex_integrity import duplicate, package_digest

    if (record.get("status") != "current" or not current_path or not prior_backup_path
            or not _codex_backup_snapshot_root(user_home, backup_path)
            or not _codex_backup_snapshot_root(user_home, prior_backup_path)):
        return backup_path
    try:
        prior = Path(prior_backup_path).parents[1]
        if (not duplicate(user_home, backup_path)
                or not prior_sha256
                or package_digest(prior) != prior_sha256):
            return backup_path
    except (OSError, ValueError, RuntimeError, IndexError):
        return backup_path
    record["backup_path"] = prior_backup_path
    record["backup_sha256"] = prior_sha256
    return prior_backup_path


def _restore_executable(path: str, backup_path: str) -> bool:
    parent = os.path.dirname(path)
    try:
        descriptor, temporary_path = tempfile.mkstemp(
            dir=parent,
            prefix=".basaltwater-rollback-",
        )
        os.close(descriptor)
        os.unlink(temporary_path)
        try:
            os.symlink(backup_path, temporary_path)
            os.replace(temporary_path, path)
        finally:
            try:
                os.unlink(temporary_path)
            except FileNotFoundError:
                pass
    except OSError:
        return False
    return True


def _claude_versions_dir(home: str) -> str:
    return os.path.join(home, ".local", "share", "claude", "versions")


def _claude_native_target(path: str, home: str) -> Optional[str]:
    """Return the installed release a native-installer Claude launcher selects.

    Claude Code's installer keeps ``~/.local/bin/claude`` as a symlink into
    ``~/.local/share/claude/versions``. It moves only a launcher of that form;
    it treats any other launcher as custom, leaves it where it points and
    stops pruning old releases.
    """
    launcher = os.path.join(home, ".local", "bin", "claude")
    if os.path.abspath(path) != launcher or not os.path.islink(launcher):
        return None
    versions = _claude_versions_dir(home)
    resolved = os.path.realpath(launcher)
    if os.path.dirname(resolved) != os.path.realpath(versions) or not os.path.isfile(resolved):
        return None
    return os.path.join(versions, os.path.basename(resolved))


def _link_or_copy(source: str, destination: str) -> None:
    """Atomically place a file, sharing its inode when the filesystem allows."""
    descriptor, temporary_path = tempfile.mkstemp(
        dir=os.path.dirname(destination),
        prefix=f".{os.path.basename(destination)}-",
    )
    os.close(descriptor)
    try:
        os.unlink(temporary_path)
        try:
            os.link(source, temporary_path)
        except OSError:
            shutil.copy2(source, temporary_path)
            with open(temporary_path, "rb") as file_obj:
                os.fsync(file_obj.fileno())
        os.replace(temporary_path, destination)
    finally:
        try:
            os.unlink(temporary_path)
        except FileNotFoundError:
            pass


def _restore_claude_launcher(path: str, backup_path: str, target: str) -> bool:
    """Roll back by selecting the earlier release so the installer keeps the launcher."""
    try:
        if not os.path.isfile(target):
            # The installer pruned that release; return the retained copy.
            _link_or_copy(backup_path, target)
    except OSError:
        return _restore_executable(path, backup_path)
    return _restore_executable(path, target)


def _release_claude_backup(record: JSONDict, backup_path: str, target: str) -> None:
    """Leave recovery to the installer once the launcher is back under its control.

    The installer keeps the previous release beside the current one. A
    retained link would instead keep a release it later prunes on disk.
    """
    try:
        os.unlink(backup_path)
    except FileNotFoundError:
        pass
    except OSError:
        return
    if os.path.isfile(target):
        record["backup_path"] = target
    else:
        record.pop("backup_path", None)


def _reclaim_claude_launcher(path: str, home: str, version: Optional[str]) -> Optional[str]:
    """Hand a launcher an earlier rollback left on the backup back to the installer."""
    _ensure_imports("_tool_version")
    launcher = os.path.join(home, ".local", "bin", "claude")
    backup = os.path.join(
        home, ".local", "state", "basaltwater", "agent-backups", "claude.previous",
    )
    versions = _claude_versions_dir(home)
    if (
        os.path.abspath(path) != launcher
        or not os.path.islink(launcher)
        or os.path.realpath(launcher) != os.path.realpath(backup)
        or not version
        or not os.path.isdir(versions)
    ):
        return None
    name = version.split()[0]
    if not _CLAUDE_RELEASE_NAME.fullmatch(name):
        return None
    target = os.path.join(versions, name)
    try:
        if not os.path.isfile(target):
            _link_or_copy(backup, target)
    except OSError:
        return None
    if not _restore_executable(launcher, target):
        return None
    if _tool_version("claude", launcher) == version and _tool_smoke_test(launcher):
        return target
    _restore_executable(launcher, backup)
    return None


def _download_codex_installer(directory: str) -> tuple[str, str]:
    _ensure_imports("download_installer")
    path, _state_path, record = download_installer("codex", directory)
    return path, record["observed_sha256"]


def _invoke_agent_update(tool: str, path: str, home: str) -> JSONDict:
    _ensure_imports("CommandTimeoutError", "POLICIES", "run_command")
    owner = _validate_update_identity(home)
    environment = _agent_update_environment(home, owner)
    installer_path: Optional[str] = None
    installer_sha256: Optional[str] = None
    if tool == "codex":
        installer_path, installer_sha256 = _download_codex_installer(
            os.path.dirname(_state_path(home)),
        )
        command = ["/bin/sh", installer_path]
        method = POLICIES["codex"][0]
    elif tool == "claude":
        command = [path, "update"]
        method = "claude update"
    else:
        command = [path, "upgrade"]
        method = "opencode upgrade"

    try:
        result = run_command(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=_UPDATE_TIMEOUT_SECONDS,
            env=environment,
            cwd=home,
            input_data="",
        )
        return {
            "returncode": result.returncode,
            "method": method,
            "installer_sha256": installer_sha256,
        }
    except CommandTimeoutError:
        return {
            "returncode": None,
            "method": method,
            "installer_sha256": installer_sha256,
            "failure": "timeout",
        }
    except OSError:
        return {
            "returncode": None,
            "method": method,
            "installer_sha256": installer_sha256,
            "failure": "execution_error",
        }
    finally:
        if installer_path:
            try:
                os.unlink(installer_path)
            except FileNotFoundError:
                pass


def _update_method(tool: str) -> str:
    if tool == "codex":
        _ensure_imports("POLICIES")
        return POLICIES["codex"][0]
    return f"{tool} {'update' if tool == 'claude' else 'upgrade'}"


@contextmanager
def _agent_update_lock(home: str) -> Iterator[None]:
    """Serialize backup, activation, and pruning across setup/update runs."""
    directory = os.path.dirname(_state_path(home))
    current = home
    for component in os.path.relpath(directory, home).split(os.sep):
        current = os.path.join(current, component)
        if os.path.islink(current):
            raise ValueError("Unsafe agent update state directory")
        os.makedirs(current, mode=0o700, exist_ok=True)
        if os.stat(current).st_uid != os.geteuid():
            raise ValueError("Agent update state must belong to the invoking user")
    descriptor = os.open(os.path.join(directory, "agent-update.lock"),
                         os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid():
            raise ValueError("Unsafe agent update lock")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("Another agent update is running; retry after it finishes") from exc
        yield
    finally:
        os.close(descriptor)


def update_agent_tools(
    tools: StrList,
    *,
    home: Optional[str] = None,
    dry_run: bool = False,
) -> list[JSONDict]:
    """Update user-installed agents under one account-scoped transaction lock."""
    _ensure_imports(
        "POLICIES", "_tool_path", "_tool_version", "codex_package_for_executable",
        "codex_update_supported", "prune_codex_update_backups", "user_paths",
        "validate_filesystem_path", "validate_package_name", "write_json_atomic",
    )
    _validate_update_tools(tools)
    user_home = os.path.abspath(home or os.path.expanduser("~"))
    validate_filesystem_path(user_home, must_exist=True)
    _validate_update_identity(user_home)
    if dry_run:
        return _update_agent_tools_locked(tools, home=user_home, dry_run=True)
    with _agent_update_lock(user_home):
        return _update_agent_tools_locked(tools, home=user_home)


def _update_agent_tools_locked(
    tools: StrList,
    *,
    home: str,
    dry_run: bool = False,
) -> list[JSONDict]:
    """Update user-installed agents and persist non-secret verification records."""
    user_home = home
    state_path = _state_path(user_home)
    state = _load_update_state(state_path) if not dry_run else None
    results: list[JSONDict] = []

    for tool in dict.fromkeys(tools):
        path = _tool_path(tool, user_home)
        before_version = _tool_version(tool, path) if path else None
        record: JSONDict = {
            "tool": tool,
            "path": path,
            "method": _update_method(tool),
            "channel_policy": POLICIES[tool][2],
            "before_version": before_version,
            "after_version": before_version,
            "status": "planned" if dry_run else "failed",
            "rollback": False,
        }
        if not path:
            record["failure"] = "not_installed"
            record["status"] = "failed"
            results.append(record)
            continue
        if not user_paths.path_within(path, user_home) or (
            tool == "codex" and not codex_update_supported(user_home, path)
        ):
            record["failure"] = "not_user_managed"
            record["status"] = "failed"
            results.append(record)
            continue
        if not before_version or not _tool_smoke_test(path):
            record["failure"] = "pre_update_verification"
            record["status"] = "failed"
            results.append(record)
            continue
        if dry_run:
            results.append(record)
            continue

        assert state is not None
        prior_record = state["tools"].get(tool)
        prior_backup_path = (
            prior_record.get("backup_path")
            if isinstance(prior_record, dict) and isinstance(prior_record.get("backup_path"), str)
            else None
        )
        attempted_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        record["attempted_at"] = attempted_at
        if tool == "codex":
            from lib.agent.codex_integrity import package_digest, verified_current

            if verified_current(user_home, before_version):
                record.update(status="current", returncode=0, channel_verified=True)
                if prior_backup_path:
                    record["backup_path"] = prior_backup_path
                    if "backup_sha256" in prior_record:
                        record["backup_sha256"] = prior_record["backup_sha256"]
                # Keep interrupted recovery evidence intact.
                if not isinstance(prior_record, dict) or prior_record.get("status") != "in_progress":
                    state["tools"][tool] = record
                    _save_update_state(state_path, state)
                results.append(record)
                continue
        native_target = None
        if tool == "claude":
            native_target = _claude_native_target(path, user_home) or _reclaim_claude_launcher(
                path, user_home, before_version,
            )
        try:
            backup_path = _backup_executable(tool, path, user_home)
            if tool == "codex" and _codex_backup_snapshot_root(user_home, backup_path):
                record["backup_sha256"] = package_digest(Path(backup_path).parents[1])
        except (OSError, ValueError, IndexError):
            record["failure"] = "backup_error"
            if not prior_backup_path:
                state["tools"][tool] = record
                _save_update_state(state_path, state)
            results.append(record)
            continue
        record["backup_path"] = backup_path
        state["tools"][tool] = {**record, "status": "in_progress"}
        _save_update_state(state_path, state)

        try:
            invocation = _invoke_agent_update(tool, path, user_home)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            invocation = {
                "returncode": None,
                "method": _update_method(tool),
                "installer_sha256": None,
                "failure": "download_error",
            }
        record.update(invocation)
        current_path = _tool_path(tool, user_home)
        after_version = _tool_version(tool, current_path) if current_path else None
        smoke_ok = bool(current_path and _tool_smoke_test(current_path))
        record["path"] = current_path
        record["after_version"] = after_version

        owned_codex = tool != "codex" or bool(
            current_path and codex_update_supported(user_home, current_path)
        )
        if invocation.get("returncode") == 0 and after_version and smoke_ok and owned_codex:
            record["status"] = "updated" if after_version != before_version else "current"
            if native_target and current_path and _claude_native_target(current_path, user_home):
                _release_claude_backup(record, backup_path, native_target)
            elif tool == "codex" and record["status"] == "current":
                backup_path = _release_redundant_codex_backup(
                    user_home,
                    record,
                    prior_record.get("backup_sha256") if isinstance(prior_record, dict) else None,
                    backup_path,
                    prior_backup_path,
                    current_path,
                )
        else:
            record["status"] = "failed"
            if "failure" not in record:
                record["failure"] = (
                    "updater_exit" if invocation.get("returncode") != 0 else "post_update_verification"
                )
            if after_version != before_version or not smoke_ok or (
                tool == "codex" and codex_package_for_executable(user_home, backup_path) is not None
            ):
                restored = (
                    _restore_claude_launcher(path, backup_path, native_target)
                    if native_target
                    else _restore_executable(path, backup_path)
                )
                restored_version = _tool_version(tool, path) if restored else None
                restored_smoke = restored and _tool_smoke_test(path)
                record["rollback"] = bool(
                    restored
                    and restored_version == before_version
                    and restored_smoke
                )
                if restored:
                    record["path"] = path
                    record["after_version"] = restored_version
                if restored and not record["rollback"]:
                    record["rollback_failure"] = "verification"

        state["tools"][tool] = record
        _save_update_state(state_path, state)
        if tool == "codex":
            try:
                prune_codex_update_backups(user_home, backup_path)
            except (OSError, ValueError):
                record["backup_cleanup_deferred"] = True
                _save_update_state(state_path, state)
        results.append(record)

    return results


def inspect_agent_tools(tools: StrList, home: Optional[str] = None) -> list[JSONDict]:
    """Return non-secret installation and credential status for selected tools."""
    _ensure_imports(
        "_tool_path", "_tool_version", "codex_auth_is_healthy", "inspect_antigravity_auth_sources",
        "inspect_claude_auth_sources", "inspect_codex_auth_file", "inspect_opencode_auth_file",
        "inspect_opencode_database",
    )
    user_home = home or os.path.expanduser("~")
    results: list[JSONDict] = []
    for tool in tools:
        path = _tool_path(tool, user_home)
        credential_relative = _CREDENTIAL_PATHS.get(tool)
        credential_path = (
            os.path.join(user_home, credential_relative)
            if credential_relative
            else None
        )
        credential_present = bool(credential_path and os.path.exists(credential_path))
        result: JSONDict = {
            "tool": tool,
            "installed": path is not None,
            "path": path,
            "version": _tool_version(tool, path) if path else None,
            "credential": credential_present if credential_relative else None,
        }
        if tool == "codex" and credential_present and credential_path:
            credential_status = inspect_codex_auth_file(credential_path)
            result["credential_status"] = credential_status
            result["credential_healthy"] = codex_auth_is_healthy(
                credential_status
            )
        if tool == "opencode" and credential_path:
            database = inspect_opencode_database(credential_path)
            if database is not None:
                result["credential_status"] = database
                result["credential"] = (database.get("console_oauth_present") or database.get("zen_api_key_present")
                                        or database.get("go_api_key_present"))
            elif credential_present:
                result["credential_status"] = inspect_opencode_auth_file(credential_path)
        if tool == "claude":
            # Names and paths only: settings, managed policy and T3 can replace the stored sign-in.
            result["credential_overrides"] = inspect_claude_auth_sources(user_home)
        if tool == "antigravity":
            # Names and paths only: settings, admin policy and T3 can alter the active route.
            result["credential_overrides"] = inspect_antigravity_auth_sources(user_home)
        result["healthy"] = bool(result["version"]) and result.get("credential_healthy") is not False
        results.append(result)
    return results


def _codex_browser_registration(home: str) -> bool | None:
    _ensure_imports("browser_registrations")
    return browser_registrations("chromium", home, wrapper=_BROWSER_MCP_WRAPPER)["codex"]


def _opencode_browser_registration(home: str) -> bool:
    _ensure_imports("browser_registrations")
    return browser_registrations("chromium", home, wrapper=_BROWSER_MCP_WRAPPER)["opencode"] is True


def _browser_launcher_features(path: Optional[str] = None) -> JSONDict:
    """Report whether the launcher has the current safe browser defaults."""
    from lib.service_node import SERVICE_NODE

    def read_launcher(launcher_path: str) -> str:
        try:
            with open(launcher_path, encoding="utf-8") as file_obj:
                return file_obj.read()
        except OSError:
            return ""

    content = read_launcher(path or _BROWSER_MCP_WRAPPER)
    doctor = read_launcher(_BROWSER_DOCTOR_WRAPPER)
    return {
        "service_node": any(f"exec {SERVICE_NODE} {cli}" in content for cli in (
            _BROWSER_MCP_CLI, '"$release/node_modules/@playwright/mcp/cli.js"',
        ))
        and "unset NODE_OPTIONS NODE_PATH" in content
        and f"{SERVICE_NODE} {_BROWSER_SMOKE_SCRIPT}" in doctor
        and "unset NODE_OPTIONS NODE_PATH" in doctor,
        "browser_selection": (
            'browser_path="$(' in content
            and any(f"{name}.executablePath()" in content for name in ("chromium", "engine"))
            and '--executable-path "$browser_path"' in content
        ),
        "private_evidence": (
            'output_dir="$HOME/.local/state/basaltwater/playwright-mcp"' in content
            and '--output-dir "$output_dir"' in content
            and "umask 077" in content
        ),
        "bounded_evidence": (
            f"--output-max-size {_BROWSER_OUTPUT_MAX_BYTES}" in content
        ),
        "coordinate_input": "--caps vision" in content,
        "webgl_settle_delay": "--timeout-settle 1000" in content,
    }


def _browser_launchers_secure(
    paths: Optional[tuple[str, ...]] = None,
    *,
    uid_map_path: str = "/proc/self/uid_map",
    overflow_uid_path: str = "/proc/sys/kernel/overflowuid",
) -> bool | None:
    """Verify launcher security, leaving unmapped ownership unverified.

    A user namespace can expose an unmapped host owner as the overflow UID.
    That view establishes neither root ownership nor an unsafe host owner.
    Callers must require True before executing or registering a launcher.
    """
    launcher_paths = paths or (_BROWSER_MCP_WRAPPER, _BROWSER_DOCTOR_WRAPPER)
    try:
        with open(uid_map_path, encoding="ascii") as stream:
            uid_map = [tuple(map(int, line.split())) for line in stream]
        if not uid_map or any(
            len(entry) != 3 or min(entry) < 0 or entry[2] == 0
            for entry in uid_map
        ):
            raise ValueError("Invalid UID map")
        with open(overflow_uid_path, encoding="ascii") as stream:
            overflow_uid = int(stream.read().strip())
        if not 0 <= overflow_uid < 2**32:
            raise ValueError("Invalid overflow UID")
    except (OSError, UnicodeError, ValueError):
        uid_map = []
        overflow_uid = None

    unverified = False
    for path in launcher_paths:
        try:
            metadata = os.lstat(path)
        except FileNotFoundError:
            return False
        except OSError:
            unverified = True
            continue
        if (
            not stat.S_ISREG(metadata.st_mode)
            or stat.S_IMODE(metadata.st_mode) & 0o022
        ):
            return False
        if not uid_map:
            unverified = True
        elif metadata.st_uid == overflow_uid and not any(
            outside == 0 for _inside, outside, _length in uid_map
        ):
            unverified = True
        elif metadata.st_uid != 0 or not any(
            inside == outside == 0 for inside, outside, _length in uid_map
        ):
            return False
    return None if unverified else True


def _browser_argument_value(arguments: list[str], option: str) -> Optional[str]:
    """Return one command-line option value without exposing the full process."""
    for index, argument in enumerate(arguments):
        if argument == option and index + 1 < len(arguments):
            return arguments[index + 1]
        if argument.startswith(f"{option}="):
            return argument.split("=", 1)[1]
    return None


def _browser_process_has_managed_defaults(
    arguments: list[str],
    home: str,
) -> bool:
    """Return whether one active MCP process has the current safe arguments."""
    from lib.service_node import SERVICE_NODE

    capabilities = (_browser_argument_value(arguments, "--caps") or "").split(",")
    engine = _browser_argument_value(arguments, "--browser") or "chromium"
    output = os.path.join(home, ".local", "state", "basaltwater", "playwright-mcp")
    if engine == "firefox":
        output = os.path.join(output, "firefox")
    executable_path = _browser_argument_value(arguments, "--executable-path")
    browser_cache = os.path.realpath(
        os.path.join(home, ".cache", "ms-playwright")
    )
    try:
        managed_executable = bool(
            executable_path
            and os.path.isabs(executable_path)
            and os.path.commonpath((os.path.realpath(executable_path), browser_cache))
            == browser_cache
            and os.path.isfile(executable_path)
            and os.access(executable_path, os.X_OK)
        )
    except ValueError:
        managed_executable = False
    return bool(
        arguments and arguments[0] == SERVICE_NODE
        and "--headless" in arguments
        and "--isolated" in arguments
        and managed_executable
        and "vision" in capabilities
        and engine in {"chromium", "firefox"}
        and _browser_argument_value(arguments, "--output-dir")
        == output
        and _browser_argument_value(arguments, "--timeout-settle") == "1000"
        and _browser_argument_value(arguments, "--output-max-size")
        == str(_BROWSER_OUTPUT_MAX_BYTES)
        and "--ignore-https-errors" not in arguments
        and "--no-sandbox" not in arguments
    )


def _browser_running_processes(
    home: str,
    proc_root: str = "/proc",
) -> JSONDict:
    """Count active managed MCP servers that predate the current launcher."""
    try:
        owner_uid = os.stat(home).st_uid
        entries = list(os.scandir(proc_root))
    except OSError:
        return {"total": 0, "stale": 0, "inspected": False}

    total = 0
    stale = 0
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            if entry.stat(follow_symlinks=False).st_uid != owner_uid:
                continue
            with open(os.path.join(entry.path, "cmdline"), "rb") as file_obj:
                payload = file_obj.read(16 * 1024)
        except OSError:
            continue
        arguments = [
            os.fsdecode(value)
            for value in payload.split(b"\0")
            if value
        ]
        if (not any(arg in (_BROWSER_MCP_CLI, _LEGACY_BROWSER_MCP_CLI)
                    or _VERSIONED_BROWSER_MCP_CLI.fullmatch(arg) for arg in arguments)
                or "--isolated" not in arguments):
            continue
        total += 1
        if not _browser_process_has_managed_defaults(arguments, home):
            stale += 1
    return {"total": total, "stale": stale, "inspected": True}


def inspect_browser_automation(
    home: Optional[str] = None,
    *,
    run_smoke: bool = True,
) -> JSONDict:
    """Verify local launchers, selected-agent registration, and browser startup."""
    _ensure_imports("_browser_workflow_skills", "_tool_path", "browser_registrations")
    user_home = home or os.path.expanduser("~")
    launchers_installed = all(
        os.path.isfile(path) and os.access(path, os.X_OK)
        for path in (_BROWSER_MCP_WRAPPER, _BROWSER_DOCTOR_WRAPPER)
    )
    launchers_secure = _browser_launchers_secure()
    launcher_features = _browser_launcher_features()
    managed_defaults = all(bool(value) for value in launcher_features.values())
    running_processes = _browser_running_processes(user_home)
    processes_current = bool(
        running_processes.get("inspected") is not True
        or int(running_processes.get("stale", 0)) == 0
    )
    workflow_skills = _browser_workflow_skills(user_home)
    workflow_skill_ready = bool(
        len(workflow_skills) == 1
        and workflow_skills[0] in _PLAYWRIGHT_BROWSER_AGENT_SKILL_NAMES
    )

    registrations: JSONDict = {}
    if _tool_path("codex", user_home):
        registrations["codex"] = _codex_browser_registration(user_home)
    if _tool_path("opencode", user_home):
        registrations["opencode"] = _opencode_browser_registration(user_home)

    smoke_test: bool | None = None
    if (launchers_installed and launchers_secure is True and run_smoke
            and launcher_features.get("service_node") is True):
        environment = os.environ.copy()
        environment["HOME"] = user_home
        try:
            from lib.service_node import verify_service_node

            verify_service_node()
            result = subprocess.run(
                [_BROWSER_DOCTOR_WRAPPER],
                check=False,
                capture_output=True,
                text=True,
                timeout=_BROWSER_DOCTOR_TIMEOUT_SECONDS,
                env=environment,
                cwd=user_home,
            )
            smoke_test = result.returncode == 0 and result.stdout.strip() == "browser-ready"
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
            smoke_test = False

    registrations_ready = bool(
        registrations and all(bool(value) for value in registrations.values())
    )
    registration_unknown = any(value is None for value in registrations.values())
    configured = bool(
        launchers_installed
        and launchers_secure is True
        and managed_defaults
        and registrations_ready
        and workflow_skill_ready
    )
    healthy = configured and processes_current and smoke_test if run_smoke else None
    issues: list[str] = []
    if launchers_secure is None:
        issues.append("launchers_unverified")
    if not launchers_installed:
        if launchers_secure is not None:
            issues.append("launchers_missing")
    else:
        if launchers_secure is False:
            issues.append("launchers_unsafe")
        if launcher_features.get("browser_selection") is not True:
            issues.append("mcp_browser_selection_missing")
        if not all(
            bool(value)
            for feature, value in launcher_features.items()
            if feature != "browser_selection"
        ):
            issues.append("managed_defaults_stale")
    if not registrations_ready:
        issues.append("registration_unverified" if registration_unknown else "registration_missing")
    if not workflow_skill_ready:
        issues.append("workflow_skill_missing_or_stale")
    if smoke_test is False:
        issues.append("smoke_test_failed")
    if not processes_current:
        issues.append("stale_processes")

    remediation: str | None = None
    if "launchers_unsafe" in issues:
        remediation = "inspect_launcher_security_then_rerun_saved_setup"
    elif "launchers_unverified" in issues:
        remediation = "verify_launchers_from_host"
    elif "launchers_missing" in issues or "registration_missing" in issues:
        remediation = "rerun_setup_with_browser_automation"
    elif "registration_unverified" in issues:
        remediation = "use_python_with_toml_support"
    elif (
        "mcp_browser_selection_missing" in issues
        or "managed_defaults_stale" in issues
        or "workflow_skill_missing_or_stale" in issues
    ):
        remediation = "rerun_saved_setup"
    elif "stale_processes" in issues:
        remediation = "restart_agent_sessions"
    elif "smoke_test_failed" in issues:
        remediation = "inspect_browser_runtime"
    return {
        "capability": "browser",
        "engine": "chromium",
        "context": "managed-mcp",
        "network_origin": "host",
        "discovered": launchers_installed,
        "launchable": smoke_test,
        "mcp_registered": None if registration_unknown else registrations_ready,
        "application_tested": False,
        "installed": launchers_installed,
        "path": _BROWSER_MCP_WRAPPER if launchers_installed else None,
        "launchers_secure": launchers_secure,
        "launcher_features": launcher_features,
        "managed_defaults": managed_defaults,
        "running_processes": running_processes,
        "registrations": registrations,
        "workflow_skills": list(workflow_skills),
        "workflow_skill_ready": workflow_skill_ready,
        "configured": configured,
        "smoke_test": smoke_test,
        "healthy": healthy,
        "issues": issues,
        "remediation": remediation,
    }


def _read_meminfo(path: str = "/proc/meminfo") -> dict[str, int]:
    """Read byte values from Linux meminfo without relying on locale output."""
    values: dict[str, int] = {}
    try:
        with open(path, encoding="utf-8") as file_obj:
            for line in file_obj:
                key, separator, raw_value = line.partition(":")
                if not separator:
                    continue
                fields = raw_value.split()
                if not fields:
                    continue
                try:
                    value = int(fields[0])
                except ValueError:
                    continue
                if len(fields) > 1 and fields[1].lower() == "kb":
                    value *= 1024
                values[key] = value
    except OSError:
        return {}
    return values


def _read_memory_capacity_bytes(
    path: str = "/sys/devices/system/memory",
) -> int:
    """Return guest-visible memory capacity, including ballooned-out pages.

    Linux ``MemTotal`` can reflect only the memory currently available to a
    dynamically sized guest.  The sysfs memory-block inventory continues to
    describe the guest's configured capacity, which is the value relevant to
    sizing recommendations.
    """

    block_size_path = os.path.join(path, "block_size_bytes")
    try:
        with open(block_size_path, encoding="utf-8") as file_obj:
            block_size = int(file_obj.read().strip(), 16)
        if block_size <= 0:
            return 0
        block_count = sum(
            1
            for entry in os.scandir(path)
            if re.fullmatch(r"memory[0-9]+", entry.name)
            and entry.is_dir(follow_symlinks=False)
        )
    except (OSError, ValueError):
        return 0
    return block_size * block_count


def _systemd_properties(
    units: tuple[str, ...],
    properties: tuple[str, ...],
    *,
    user: bool = False,
) -> dict[str, dict[str, str]]:
    """Share one timeout across the requested units and retain partial observations by Id."""
    _ensure_imports("_run_check")
    command = ["systemctl"]
    if user:
        command.append("--user")
    command.extend(["show", *units, "--no-pager", "--property=Id," + ",".join(properties)])
    result = _run_check(command)
    observed = {}
    for block in (result.stdout or "").split("\n\n"):
        fields = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if fields.get("Id") in units:
            observed[fields["Id"]] = fields
    return observed


def _optional_systemd_integer(value: Optional[str]) -> Optional[int]:
    try:
        return int(value) if value not in (None, "", "[not set]") else None
    except ValueError:
        return None


def _maintenance_status(home: Optional[str] = None) -> JSONDict:
    from lib.maintenance_results import RESTART_UNIT, saved_result

    _ensure_imports("format_timer_next_trigger")
    home = home or pwd.getpwuid(os.getuid()).pw_dir
    units: JSONDict = {}
    warnings: list[str] = []
    errors: list[str] = []
    service_names = (
        *_AGENT_HOST_MAINTENANCE_UNITS,
        *_AGENT_HOST_OPTIONAL_MAINTENANCE_UNITS,
    )
    observations = _systemd_properties(
        tuple(f"{name}.{kind}" for name in service_names for kind in ("timer", "service")),
        ("LoadState", "ActiveState", "UnitFileState", "Unit", "NextElapseUSecRealtime",
         "NextElapseUSecMonotonic", "Result", "ExecMainStatus", "ExecMainExitTimestampMonotonic",
         "InvocationID"),
    )
    for service_name in service_names:
        timer_name = f"{service_name}.timer"
        service_unit = f"{service_name}.service"
        timer = observations.get(timer_name, {})
        service = observations.get(service_unit, {})
        if (
            service_name in _AGENT_HOST_OPTIONAL_MAINTENANCE_UNITS
            and timer.get("LoadState") == "not-found"
            and service.get("LoadState") == "not-found"
        ):
            continue
        loaded = timer["LoadState"] == "loaded" if "LoadState" in timer else None
        enabled = timer["UnitFileState"] in {"enabled", "enabled-runtime"} if "UnitFileState" in timer else None
        active = timer["ActiveState"] == "active" if "ActiveState" in timer else None
        result = service.get("Result") or None
        # systemd reports success and status 0 before the service has run.
        main_exited = (_optional_systemd_integer(service.get("ExecMainExitTimestampMonotonic")) or 0) > 0
        exit_status = _optional_systemd_integer(service.get("ExecMainStatus")) if main_exited else None
        if result == "success" and not main_exited:
            result = None
        saved = saved_result(service_name, home) if service.get("LoadState") != "not-found" else None
        source = "systemd" if result is not None else None
        if source is not None and saved is not None and saved["run_id"] != service.get("InvocationID"):
            saved = None  # An older run. Its details do not describe this result.
        elif source is None and saved is not None:
            source, result, exit_status = "saved", saved["result"], saved["exit_status"]
        units[service_name] = {
            "loaded": loaded,
            "enabled": enabled,
            "active": active,
            "last_result": result,
            "last_exit_status": exit_status,
            "last_result_source": source,
            "last_completed": saved["completed_at"] if saved else None,
            "reclaimed_bytes": saved["reclaimed_bytes"] if saved else None,
            "deferred": saved["deferred"] if saved else [],
            "next_run": format_timer_next_trigger(timer) if loaded else None,
        }
        if service_name == RESTART_UNIT:
            units[service_name]["restart_decision"] = saved.get("restart_decision") if saved else None
        if None in (loaded, enabled, active) or not service.get("LoadState"):
            warnings.append(f"{service_name} maintenance state could not be inspected; service-manager access may be unavailable")
        if loaded and timer.get("Unit") != service_unit:
            warnings.append(f"{timer_name} does not report {service_unit} as its target")
        if service.get("LoadState") not in (None, "loaded"):
            warnings.append(f"{service_unit} is not loaded")
        if source == "saved" and result == "signal" and saved["signal"] == "TERM":
            # Usually the reboot itself. The next scheduled run finishes the work.
            warnings.append(f"{service_name} maintenance was stopped before it finished")
        elif service.get("ActiveState") == "failed" or result not in (None, "success", "exec-condition"):
            errors.append(f"{service_name} maintenance last failed")
        if False in (loaded, enabled, active):
            warnings.append(f"{timer_name} is not enabled and active")
    return {
        "units": units,
        "warnings": warnings,
        "errors": errors,
    }


def _sample_swap_activity(path: str = "/proc/vmstat") -> JSONDict:
    """Sample swap counters for one second; lifetime totals are not activity."""
    def read() -> tuple[int, int]:
        with open(path, encoding="utf-8") as stream:
            values = dict(line.split() for line in stream if line.startswith(("pswpin ", "pswpout ")))
        counters = (int(values["pswpin"]), int(values["pswpout"]))
        if min(counters) < 0:
            raise ValueError("Negative swap counters")
        return counters

    try:
        before = read()
        start = time.monotonic()
        time.sleep(1)
        after = read()
        elapsed = time.monotonic() - start
        delta = tuple(end - initial for initial, end in zip(before, after))
        if min(delta) < 0 or elapsed <= 0:
            raise ValueError("Invalid swap sample")
    except (OSError, ValueError, KeyError):
        return {"status": "unknown"}
    return {
        "status": "active" if any(delta) else "idle",
        "sample_seconds": round(elapsed, 3),
        "pages_in": delta[0],
        "pages_out": delta[1],
    }


def _same_filesystem(first: str, second: str) -> bool:
    try:
        return os.stat(first).st_dev == os.stat(second).st_dev
    except OSError:
        return False


def inspect_host_readiness(
    home: Optional[str] = None,
    *,
    meminfo_path: str = "/proc/meminfo",
    memory_sysfs_path: str = "/sys/devices/system/memory",
    container_storage: bool = False,
) -> JSONDict:
    """Report resource headroom and recurring-maintenance health for an agent VM."""
    _ensure_imports(
        "T3_USER_UNIT_RELATIVE", "_agent_storage_inventory", "cleanup_codex_standalone_releases",
        "filesystem_usage_percent", "inspect_agent_maintenance", "inspect_container_storage",
        "inspect_service_memory", "inspect_workload_limits", "sanitize_t3_resources",
        "validate_filesystem_path",
    )
    user_home = os.path.abspath(home or os.path.expanduser("~"))
    warnings: list[str] = []
    errors: list[str] = []
    meminfo = _read_meminfo(meminfo_path)
    memory_total = meminfo.get("MemTotal", 0)
    memory_capacity = max(
        memory_total,
        _read_memory_capacity_bytes(memory_sysfs_path),
    )
    memory_ballooned = bool(
        memory_total
        and memory_capacity
        and memory_total * 10 < memory_capacity * 9
    )
    memory_available = meminfo.get("MemAvailable", 0)
    swap_total = meminfo.get("SwapTotal", 0)
    swap_free = meminfo.get("SwapFree", 0)
    swap_used = max(0, swap_total - swap_free)
    if (
        memory_capacity
        and memory_capacity < _AGENT_HOST_MIN_RECOMMENDED_MEMORY
    ):
        warnings.append(
            "memory is below the 4 GiB recommendation for T3 Code with browser or build workloads"
        )
    if "MemAvailable" in meminfo and memory_available < _AGENT_HOST_LOW_AVAILABLE_MEMORY:
        warnings.append("available memory is below 512 MiB")
    swap_activity = _sample_swap_activity() if swap_total else {"status": "disabled"}
    if swap_activity["status"] == "active":
        warnings.append("swap I/O occurred during the one-second sample; check sustained memory pressure under normal workload")
    elif swap_activity["status"] == "unknown" and swap_used:
        warnings.append("swap is in use but current swap activity could not be inspected")

    def filesystem_capacity(path: str) -> JSONDict:
        validate_filesystem_path(path)
        try:
            disk = shutil.disk_usage(path)
            usage_percent = filesystem_usage_percent(disk.used, disk.free)
            if disk.total <= 0 or usage_percent is None:
                raise ValueError("Filesystem capacity unavailable")
        except (OSError, ValueError):
            return {"available": False}
        return {
            "total_bytes": disk.total, "used_bytes": disk.used,
            "free_bytes": max(0, disk.free), "usage_percent": usage_percent,
        }

    def check_capacity(disk: JSONDict, label: str) -> None:
        if disk.get("available") is False:
            warnings.append(f"{label} filesystem usage could not be inspected")
        elif (
            disk["usage_percent"] >= _AGENT_HOST_DISK_CRITICAL_PERCENT
            or disk["free_bytes"] < _AGENT_HOST_DISK_CRITICAL_FREE
        ):
            errors.append(f"{label} filesystem has critical free-space pressure")
        elif (
            disk["usage_percent"] >= _AGENT_HOST_DISK_WARNING_PERCENT
            or disk["free_bytes"] < _AGENT_HOST_DISK_WARNING_FREE
        ):
            warnings.append(f"{label} filesystem has low free-space headroom")

    # Keep both observations even when the agent home and root share a disk.
    home_disk = filesystem_capacity(user_home)
    root_disk = filesystem_capacity("/")
    disk_details = {"path": user_home, **home_disk, "root_filesystem": root_disk}
    if "total_bytes" in home_disk and home_disk == root_disk and _same_filesystem(user_home, "/"):
        check_capacity(home_disk, "shared agent home and root")
    else:
        check_capacity(home_disk, "agent")
        check_capacity(root_disk, "root")

    storage = _agent_storage_inventory(user_home)
    containers = inspect_container_storage(home=user_home) if container_storage else {"requested": False, "engines": []}
    for engine in containers["engines"]:
        filesystem = engine["filesystem"]
        if filesystem.get("available") and (filesystem.get("usage_percent", 0) >= _AGENT_HOST_DISK_WARNING_PERCENT
                                             or filesystem["free_bytes"] < _AGENT_HOST_DISK_WARNING_FREE):
            warnings.append(f"{engine['engine']} container storage has low free-space headroom")
        if engine["issues"] and "engine_missing" not in engine["issues"]:
            warnings.append(f"{engine['engine']} container storage could not be fully inspected")
    for name, status in storage.get("size_status", {}).items():
        if status == "partial":
            reason = {
                "entries": "the host scan reached its entry limit",
                "time": "the host scan reached its time limit",
            }.get(storage.get("scan_limits", {}).get(name), "inspection was incomplete")
            warnings.append(f"{name} size is a lower bound because {reason}")
        elif status == "unavailable":
            warnings.append(f"{name} size could not be inspected")
    for name, threshold in _AGENT_STORAGE_WARNING_BYTES.items():
        size = storage["size_bytes"].get(name)
        if size is not None and size > threshold:
            warnings.append(f"{name} exceeds its diagnostic size threshold")
    if storage["codex_release_count"] is None:
        warnings.append("Codex standalone release count could not be inspected")
    elif storage["codex_release_count"] > 2:
        try:
            retention = cleanup_codex_standalone_releases(
                user_home, os.stat(user_home).st_uid, dry_run=True,
            )
        except (OSError, ValueError):
            warnings.append("Codex standalone release retention could not be inspected")
        else:
            if retention.errors:
                warnings.append("Codex standalone release retention could not be inspected")
            if retention.skipped:
                warnings.append("unrecognized Codex standalone release entries require inspection")
            if retention.selected:
                warnings.append("unused Codex standalone releases exceed retention policy")

    t3_properties = _systemd_properties(
        (T3_USER_UNIT_RELATIVE.name,),
        ("MemoryCurrent", "MemoryPeak", "TasksCurrent", "ControlGroup", "InvocationID",
         "ActiveEnterTimestampMonotonic", "NRestarts"),
        user=True,
    ).get(T3_USER_UNIT_RELATIVE.name, {})
    t3_resources = sanitize_t3_resources({
        "scope": "service-with-descendants",
        "memory_current_bytes": _optional_systemd_integer(
            t3_properties.get("MemoryCurrent")
        ),
        "memory_peak_bytes": _optional_systemd_integer(t3_properties.get("MemoryPeak")),
        "tasks_current": _optional_systemd_integer(t3_properties.get("TasksCurrent")),
        "invocation_id": t3_properties.get("InvocationID"),
        "active_since_monotonic_usec": _optional_systemd_integer(t3_properties.get("ActiveEnterTimestampMonotonic")),
        "restart_count": _optional_systemd_integer(t3_properties.get("NRestarts")),
        "memory_accounting": inspect_service_memory(t3_properties.get("ControlGroup")),
    })
    if (
        memory_total
        and t3_resources["memory_current_bytes"] is not None
        and int(t3_resources["memory_current_bytes"]) * 5 >= memory_total * 4
    ):
        basis = "currently ballooned guest memory" if memory_ballooned else "guest memory"
        warnings.append(f"T3 Code currently accounts for at least 80% of {basis}; this includes descendants and file cache, so check available memory and pressure")
    if (
        memory_capacity
        and t3_resources["memory_peak_bytes"] is not None
        and int(t3_resources["memory_peak_bytes"]) > memory_capacity
    ):
        warnings.append("T3 Code's historical memory peak exceeded currently observed guest capacity; peak-time capacity is unknown")

    maintenance = _maintenance_status(user_home)
    warnings.extend(str(item) for item in maintenance["warnings"])
    errors.extend(str(item) for item in maintenance["errors"])
    maintenance_hold = inspect_agent_maintenance(user_home)
    if maintenance_hold["status"] == "active":
        warnings.append(
            "automatic restarts are held until "
            f"{maintenance_hold['expires_at']}"
        )
    elif maintenance_hold["status"] == "invalid":
        warnings.append(
            "agent maintenance hold state is invalid; release and recreate it"
        )
    from lib.github_api import github_credential_readiness

    github_status, github_warning = github_credential_readiness()
    if github_warning:
        warnings.append(github_warning)
    reboot_pending = os.path.exists("/run/reboot-required") or os.path.exists("/var/run/reboot-required")
    if reboot_pending:
        warnings.append("a host reboot is pending")

    return {
        "capability": "host",
        "github_credential": github_status,
        "healthy": not errors,
        "status": "error" if errors else "warning" if warnings else "ok",
        "memory": {
            "total_bytes": memory_total or None,
            "capacity_bytes": memory_capacity or None,
            "ballooned": memory_ballooned,
            "available_bytes": memory_available if "MemAvailable" in meminfo else None,
            "swap_total_bytes": swap_total,
            "swap_used_bytes": swap_used,
            "swap_activity": swap_activity,
        },
        "disk": disk_details,
        "agent_storage": storage,
        "container_storage": containers,
        "workload_limits": inspect_workload_limits(),
        "t3_service": t3_resources,
        "maintenance": maintenance["units"],
        "maintenance_hold": maintenance_hold,
        "reboot_pending": reboot_pending,
        "warnings": warnings,
        "errors": errors,
    }


def _command_version(
    path: str,
    *arguments: str,
    environment: Optional[dict[str, str]] = None,
    cwd: Optional[str] = None,
) -> Optional[str]:
    _ensure_imports("_run_check")
    result = _run_check(
        [path, *(arguments or ("--version",))], environment=environment, cwd=cwd,
    )
    output = (result.stdout or result.stderr).strip()
    return output.splitlines()[0] if result.returncode == 0 and output else None


def _system_development_tool(name: str) -> Optional[str]:
    _ensure_imports("_UPDATE_SYSTEM_PATH")
    search_path = os.pathsep.join(("/usr/local/go/bin", _UPDATE_SYSTEM_PATH))
    return shutil.which(name, path=search_path)


def _nvm_node_bin(home: str) -> Optional[str]:
    """Resolve the active/default nvm Node bin without evaluating shell files."""
    versions_root = os.path.join(home, ".nvm", "versions", "node")
    active = shutil.which("node")
    if active:
        try:
            if os.path.commonpath((os.path.realpath(active), versions_root)) == versions_root:
                return os.path.dirname(active)
        except ValueError:
            pass

    from lib.node_toolchain import _installed_nodes, _resolve_alias, _version, satisfies

    nvm_root = Path(home) / ".nvm"
    # Resolve the actual default even when it is unsupported. Filtering here
    # would hide an unhealthy default behind another installed supported Node.
    try:
        requirement = _resolve_alias("default", nvm_root) if os.path.lexists(nvm_root / "alias/default") else "*"
        satisfies((0, 0, 0), requirement)
        versions = [(_version(path.parent.parent.name), str(path.parent))
                    for path in _installed_nodes(nvm_root)
                    if path.is_file() and satisfies(_version(path.parent.parent.name), requirement)]
    except (OSError, ValueError):
        return None
    return max(versions)[1] if versions else None


def _inspect_node_development(home: str) -> JSONDict:
    _ensure_imports("SUPPORTED_NODE_RANGE", "is_supported_node")
    nvm_script = os.path.join(home, ".nvm", "nvm.sh")
    installed = os.path.isfile(nvm_script)
    if not installed:
        return {"installed": False, "healthy": True, "issues": []}

    issues: list[str] = []
    node_bin = _nvm_node_bin(home)
    node_path = os.path.join(node_bin, "node") if node_bin else ""
    npm_path = os.path.join(node_bin, "npm") if node_bin else ""
    pnpm_path = os.path.join(node_bin, "pnpm") if node_bin else ""
    corepack_path = os.path.join(node_bin, "corepack") if node_bin else ""
    environment = os.environ.copy()
    environment["PATH"] = os.pathsep.join((node_bin or "", environment.get("PATH", "")))
    environment["COREPACK_ENABLE_NETWORK"] = "0"
    environment["COREPACK_ENABLE_PROJECT_SPEC"] = "0"
    environment["COREPACK_ENABLE_AUTO_PIN"] = "0"
    environment["COREPACK_DEFAULT_TO_LATEST"] = "0"
    # Corepack honors packageManager/devEngines in ancestor package.json files.
    # Inspect the installed tools outside the invoking project, using their own
    # Node interpreter, without downloads, project writes or temporary files.
    def version(path: str) -> Optional[str]:
        return (
            _command_version(path, environment=environment, cwd="/")
            if path and os.path.isfile(path) else None
        )

    node_version = version(node_path)
    npm_version = version(npm_path)
    pnpm_version = version(pnpm_path)
    corepack_version = version(corepack_path)
    if node_version is None:
        issues.append("node_default_missing")
    elif not is_supported_node(node_version):
        issues.append("node_default_unsupported")
    if npm_version is None:
        issues.append("node_npm_missing")
    if pnpm_version is None:
        issues.append("node_pnpm_missing")
    return {
        "installed": True,
        "healthy": not issues,
        "version": node_version,
        "npm": npm_version,
        "pnpm": pnpm_version,
        "corepack": corepack_version,
        "supported_range": SUPPORTED_NODE_RANGE,
        "issues": issues,
    }


def _inspect_go_development() -> JSONDict:
    _ensure_imports("_run_check")
    go_path = _system_development_tool("go")
    if go_path is None:
        return {"installed": False, "healthy": True, "issues": []}

    issues: list[str] = []
    # A project's go.mod or go.work can select and download another toolchain
    # even for "go version". Keep both probes on the installed compiler.
    environment = dict(os.environ, GOTOOLCHAIN="local", GOWORK="off", GOFLAGS="", GOPROXY="off")
    version = _command_version(go_path, "version", environment=environment, cwd="/")
    gofmt_path = os.path.join(os.path.dirname(go_path), "gofmt")
    gofmt = os.path.isfile(gofmt_path) and os.access(gofmt_path, os.X_OK)
    cgo_result = _run_check([go_path, "env", "CGO_ENABLED"], environment=environment, cwd="/")
    cgo_enabled = (
        cgo_result.stdout.strip()
        if cgo_result.returncode == 0 and cgo_result.stdout.strip() in {"0", "1"}
        else None
    )
    c_compiler = _system_development_tool("gcc") is not None
    if version is None or cgo_enabled is None:
        issues.append("go_unusable")
    if not gofmt:
        issues.append("gofmt_missing")
    if cgo_enabled == "1" and not c_compiler:
        issues.append("go_c_compiler_missing")
    return {
        "installed": True,
        "healthy": not issues,
        "version": version,
        "gofmt": gofmt,
        "cgo_enabled": cgo_enabled,
        "c_compiler": c_compiler,
        "issues": issues,
    }


def _inspect_godot_development(home: str) -> JSONDict:
    godot_path = _system_development_tool("godot")
    if godot_path is None:
        return {"installed": False, "healthy": True, "issues": []}

    issues: list[str] = []
    version = _command_version(godot_path)
    if version is None:
        issues.append("godot_unusable")
    template_version = version.split(".official", 1)[0] if version else ""
    template_dir = os.path.join(
        home,
        ".local",
        "share",
        "godot",
        "export_templates",
        template_version,
    )
    export_templates = bool(
        template_version
        and os.path.isfile(os.path.join(template_dir, "version.txt"))
    )
    web_templates = bool(
        export_templates
        and os.path.isfile(os.path.join(template_dir, "web_debug.zip"))
        and os.path.isfile(os.path.join(template_dir, "web_release.zip"))
    )
    return {
        "installed": True,
        "healthy": not issues,
        "version": version,
        "export_templates": export_templates,
        "web_templates": web_templates,
        "issues": issues,
    }


def inspect_development_readiness(home: Optional[str] = None) -> JSONDict:
    """Inventory managed runtimes and selected native development prerequisites."""
    from lib.game_development import inspect_native_development

    user_home = os.path.abspath(home or os.path.expanduser("~"))
    toolchains = {
        "godot": _inspect_godot_development(user_home),
        "go": _inspect_go_development(),
        "node": _inspect_node_development(user_home),
        "native": inspect_native_development(),
    }
    installed = any(bool(result["installed"]) for result in toolchains.values())
    issues = [
        str(issue)
        for result in toolchains.values()
        for issue in result.get("issues", [])
    ]
    return {
        "capability": "development",
        "installed": installed,
        "healthy": not issues,
        "toolchains": toolchains,
        "issues": issues,
    }


def run_agent_web_pair(args: argparse.Namespace) -> int:
    """Ask a remote T3 Code service to mint a one-time pairing URL."""
    _ensure_imports("build_ssh_command", "ssh_batch_mode", "validate_host", "validate_username")
    host = str(args.agent_web_host)
    username = str(args.agent_web_username)
    if not validate_host(host):
        print(f"Error: Invalid IP address or hostname: {host}")
        return 1
    if not validate_username(username):
        print(f"Error: Invalid username: {username}")
        return 1

    command = build_ssh_command(
        host,
        username,
        args.ssh_key,
        batch_mode=ssh_batch_mode(),
        remote_command="exec ~/.local/bin/t3code-pair",
        connect_timeout=30,
        server_alive_interval=30,
    )
    try:
        result = subprocess.run(command, check=False, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"Error: could not obtain T3 Code pairing URL: {exc}")
        return 1
    if result.returncode != 0:
        print(f"Error: remote T3 Code pairing command failed (exit {result.returncode})")
        return 1
    return 0


def _remote_agent_target(
    args: argparse.Namespace,
    *,
    host_attribute: str,
    username_attribute: str,
) -> tuple[str, str, Optional[str]] | None:
    _ensure_imports("validate_filesystem_path", "validate_host", "validate_username")
    host_value = getattr(args, host_attribute, None)
    username_value = getattr(args, username_attribute, None)
    ssh_key_value = getattr(args, "ssh_key", None)
    if host_value is None and username_value is None:
        if ssh_key_value:
            raise ValueError("--key requires a remote HOST and USER")
        return None
    if host_value is None or username_value is None:
        raise ValueError("remote agent operations require both HOST and USER")

    host = str(host_value)
    username = str(username_value)
    if not validate_host(host):
        raise ValueError(f"Invalid IP address or hostname: {host}")
    if not validate_username(username):
        raise ValueError(f"Invalid username: {username}")

    ssh_key: Optional[str] = None
    if ssh_key_value:
        ssh_key = os.path.abspath(os.path.expanduser(str(ssh_key_value)))
        validate_filesystem_path(ssh_key, must_exist=True)
        if not os.path.isfile(ssh_key) or not os.access(ssh_key, os.R_OK):
            raise ValueError(f"SSH private key is not a readable file: {ssh_key}")
    return host, username, ssh_key


def _run_remote_agent_lifecycle(
    target: tuple[str, str, Optional[str]],
    subcommand: str,
    remote_arguments: StrList,
    *,
    timeout: int,
) -> int:
    """Run one target-user agent lifecycle command over managed SSH."""
    _ensure_imports("build_ssh_command", "parse_json", "shell_join", "ssh_batch_mode")
    host, username, ssh_key = target
    remote_command = shell_join(
        [
            "python3",
            _REMOTE_BASALTWATER_PATH,
            "agent",
            subcommand,
            *remote_arguments,
        ]
    )
    command = build_ssh_command(
        host,
        username,
        ssh_key,
        batch_mode=ssh_batch_mode(),
        remote_command=remote_command,
        connect_timeout=30,
        server_alive_interval=30,
    )
    try:
        if "--json" in remote_arguments:
            result = subprocess.run(command, check=False, timeout=timeout, stdout=subprocess.PIPE)
            try:
                reply = parse_json(result.stdout)
                if (not isinstance(reply, dict) or type(reply.get("schema_version")) is not int
                        or reply["schema_version"] != 1 or type(reply.get("ok")) is not bool
                        or not reply["ok"] and not all(isinstance(reply.get(key), str) and reply[key]
                                                       for key in ("issue", "error"))
                        or exit_status(reply) != result.returncode):
                    raise ValueError("Invalid remote result")
            except ValueError:
                return write_result(failure("remote_result_unavailable", "No usable result arrived from the remote agent command",
                                            child_exit_code=result.returncode, **_remote_effect(subcommand, remote_arguments)))
            return write_result(reply)
        result = subprocess.run(command, check=False, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        if "--json" in remote_arguments:
            issue = "wait_timeout" if isinstance(exc, subprocess.TimeoutExpired) else exception_issue(exc)
            return write_result(failure(issue, f"Remote agent {subcommand} did not return a result",
                                        **_remote_effect(subcommand, remote_arguments)))
        print(f"Error: remote agent {subcommand} failed: {exc}")
        return 1
    return result.returncode


def _remote_effect(subcommand: str, arguments: StrList) -> JSONDict:
    mutating = (subcommand == "update" and "--dry-run" not in arguments
                or subcommand == "maintenance" and arguments[0] in {"hold", "release"}
                or subcommand == "doctor" and bool({"--fix", "--record"}.intersection(arguments)))
    return {"stage": "remote_execution", "effect": "unknown"} if mutating else {}


def _agent_failure(args: argparse.Namespace, issue: str, error: str, **fields) -> int:
    result = failure(issue, error, **fields)
    if getattr(args, "json", False):
        return write_result(result)
    print(f"Error: {error}")
    return exit_status(result)


def _record_post_update_readiness(tools: StrList) -> JSONDict:
    """Run and persist the selected post-update checks for this agent home."""
    from lib.agent.readiness import record_agent_readiness
    _ensure_imports("_t3_readiness_expected", "inspect_t3code")
    home = os.path.abspath(os.path.expanduser("~"))
    tool_results = inspect_agent_tools(tools, home=home)
    capability_results = [inspect_host_readiness(home)]
    if _t3_readiness_expected(home):
        capability_results.append(inspect_t3code(home))
    return record_agent_readiness(
        tool_results,
        capability_results,
        trigger="agent_update",
        home=home,
    )


def _readiness_failure_details(record: JSONDict) -> list[str]:
    """Return safe, actionable details for an unhealthy readiness record."""

    details: list[str] = []
    tools = record.get("tools")
    if isinstance(tools, list):
        for tool_record in tools:
            if not isinstance(tool_record, dict):
                continue
            tool = tool_record.get("tool")
            if not isinstance(tool, str) or tool_record.get("required") is False:
                continue
            if tool_record.get("installed") is not True:
                details.append(f"{tool}: executable is not available")
                continue
            if tool_record.get("healthy") is False and not tool_record.get("version"):
                details.append(f"{tool}: version check failed")
            if tool_record.get("credential_healthy") is False:
                credential_status = tool_record.get("credential_status")
                status = (
                    credential_status.get("status")
                    if isinstance(credential_status, dict)
                    else None
                )
                details.append(
                    f"{tool}: credentials need attention"
                    + (f" ({status})" if isinstance(status, str) else "")
                )

    capabilities = record.get("capabilities")
    if isinstance(capabilities, list):
        for capability_record in capabilities:
            if not isinstance(capability_record, dict):
                continue
            if capability_record.get("healthy") is True:
                continue
            capability = capability_record.get("capability")
            if not isinstance(capability, str):
                continue
            checks = capability_record.get("checks")
            required_checks = capability_record.get("required_checks")
            failed_checks = (
                [
                    check
                    for check, healthy in checks.items()
                    if isinstance(check, str) and healthy is not True
                    and (not isinstance(required_checks, list) or check in required_checks)
                ]
                if isinstance(checks, dict)
                else []
            )
            if failed_checks:
                details.append(
                    f"{capability}: failed checks: {', '.join(failed_checks)}"
                )
                continue
            issues = capability_record.get("issues")
            safe_issues = (
                [issue for issue in issues if isinstance(issue, str)]
                if isinstance(issues, list)
                else []
            )
            if safe_issues:
                details.append(f"{capability}: issues: {', '.join(safe_issues)}")
                continue
            errors = capability_record.get("errors")
            safe_errors = (
                [error for error in errors if isinstance(error, str)]
                if isinstance(errors, list)
                else []
            )
            details.append(
                f"{capability}: "
                + (
                    "errors: " + "; ".join(safe_errors)
                    if safe_errors
                    else "unhealthy"
                )
            )
    return details


def _selected_tools_readiness_healthy(
    record: JSONDict,
    selected: StrList,
) -> bool:
    """Return whether every explicitly selected tool passed readiness."""

    tools = record.get("tools")
    if not isinstance(tools, list):
        return False
    by_name = {
        tool_record.get("tool"): tool_record
        for tool_record in tools
        if isinstance(tool_record, dict)
        and isinstance(tool_record.get("tool"), str)
    }
    return all(
        isinstance(tool_record := by_name.get(tool), dict)
        and tool_record.get("installed") is True
        and tool_record.get("healthy") is not False
        and tool_record.get("credential_healthy") is not False
        for tool in selected
    )


_DELEGATED_COMMANDS = {
    "backups": ("lib.agent.backups", "run_backups_command"),
    "blender": ("lib.agent.blender", "run_blender_command"),
    "browser": ("lib.agent.browser", "run_browser_command"),
    "containers": ("lib.agent.containers", "run_containers_command"),
    "context": ("lib.agent.discovery", "run_context_command"),
    "deployment-receipt": ("lib.deployment_receipt", "run_deployment_receipt"),
    "diagnostics": ("lib.agent.diagnostics", "run_diagnostics_command"),
    "graphics": ("lib.agent.graphics", "run_graphics_command"),
    "inbox": ("lib.agent.inbox", "run_inbox_command"),
    "maintenance-agent": ("lib.maintenance_agent", "run_maintenance_agent_command"),
    "manifest": ("lib.agent.environment", "run_manifest_command"),
    "memory": ("lib.agent.memory_cli", "run_memory_command"),
    "models": ("lib.agent.models", "run_models_command"),
    "privilege": ("lib.privilege_client", "run_privilege_command"),
    "reservations": ("lib.agent.reservations", "run_reservations_command"),
    "secrets": ("lib.secret_client", "run_secrets_command"),
    "skills": ("lib.agent.skill_refresh", "run_skills_command"),
    "software": ("lib.agent.software", "run_software"),
    "storage": ("lib.agent.storage_inventory", "run_storage_command"),
    "support-bundle": ("lib.agent.support", "run_agent_support_command"),
    "tasks": ("lib.agent.tasks_cli", "run_tasks_command"),
    "test-instance": ("lib.browser_test_instance", "run_test_instance"),
    "visuals": ("lib.agent.visuals", "run_visuals_command"),
    "workspace": ("lib.agent.workspace", "run_agent_workspace_command"),
}


def run_agent_command(args: argparse.Namespace) -> int:
    """Run a local or remote agent-tool command."""
    if delegated := _DELEGATED_COMMANDS.get(args.agent_command):
        module, function = delegated
        return getattr(importlib.import_module(module), function)(args)
    handlers = {
        "auth": _run_auth_command,
        "doctor": _run_doctor_command,
        "maintenance": _run_maintenance_command,
        "resources": _run_resources_command,
        "update": _run_update_command,
        "web": _run_web_command,
    }
    handler = handlers.get(args.agent_command)
    if handler is None:
        choices = ", ".join(sorted([*_DELEGATED_COMMANDS, *handlers]))
        print(f"Error: agent command required ({choices})")
        return 1
    return handler(args)


def _run_resources_command(args: argparse.Namespace) -> int:
    _ensure_imports("inspect_workload_limits", "summarize_workload_limits")
    try:
        limits = inspect_workload_limits()
        return write_result(success(**limits, compute_summary=summarize_workload_limits(limits)))
    except (OSError, ValueError, RuntimeError) as exc:
        return write_result(failure(exception_issue(exc), str(exc)))


def _run_web_command(args: argparse.Namespace) -> int:
    if args.agent_web_command == "pair":
        return run_agent_web_pair(args)
    print("Error: agent web command required (pair)")
    return 1


def _run_auth_command(args: argparse.Namespace) -> int:
    from lib.agent.auth import (
        run_agent_auth_set,
        run_agent_auth_status,
    )

    try:
        if args.agent_auth_command == "set":
            return run_agent_auth_set(args)
        if args.agent_auth_command == "status":
            return run_agent_auth_status(args)
        if args.agent_auth_command == "login":
            from lib.agent.login import run_agent_auth_login

            return run_agent_auth_login(args)
    except (OSError, RuntimeError, ValueError, EOFError, KeyboardInterrupt) as exc:
        return _agent_failure(args, exception_issue(exc), str(exc))
    print("Error: agent auth command required (login, set, or status)")
    return 1


def _run_maintenance_command(args: argparse.Namespace) -> int:
    try:
        target = _remote_agent_target(
            args,
            host_attribute="agent_maintenance_host",
            username_attribute="agent_maintenance_username",
        )
    except ValueError as exc:
        details = {"stage": "validate_target", "effect": "none"} if args.agent_maintenance_command in {"hold", "release"} else {}
        return _agent_failure(args, "invalid_input", str(exc), **details)
    if target is not None:
        remote_arguments = [str(args.agent_maintenance_command or "")]
        if args.agent_maintenance_command == "hold":
            remote_arguments.extend(("--hours", str(args.hours)))
        if args.json:
            remote_arguments.append("--json")
        return _run_remote_agent_lifecycle(
            target,
            "maintenance",
            remote_arguments,
            timeout=60,
        )

    from lib.agent.maintenance import run_agent_maintenance_command

    return run_agent_maintenance_command(args)


def _run_update_command(args: argparse.Namespace) -> int:
    requested_tools = list(args.agent_update_tools or [])
    selected = requested_tools or list(DEFAULT_UPDATE_TOOLS)
    tools_only_readiness = bool(getattr(args, "tools_only_readiness", False))
    try:
        target = _remote_agent_target(
            args,
            host_attribute="agent_update_host",
            username_attribute="agent_update_username",
        )
    except ValueError as exc:
        return _agent_failure(args, "invalid_input", str(exc), stage="validate_target", effect="none")
    if target is not None:
        remote_arguments: StrList = []
        for tool in requested_tools:
            remote_arguments.extend(("--tool", tool))
        if args.dry_run:
            remote_arguments.append("--dry-run")
        if args.json:
            remote_arguments.append("--json")
        if tools_only_readiness:
            remote_arguments.append("--tools-only-readiness")
        return _run_remote_agent_lifecycle(
            target,
            "update",
            remote_arguments,
            timeout=(_UPDATE_TIMEOUT_SECONDS * len(selected)) + 60,
        )
    if not requested_tools:
        selected = _default_user_managed_update_tools(os.path.abspath(os.path.expanduser("~")))
        if not selected:
            if args.json:
                return write_result(success(tools=[], readiness=None))
            print("No installed user-managed terminal agents found")
            return 0
    try:
        results = update_agent_tools(selected, dry_run=args.dry_run)
    except (OSError, RuntimeError, ValueError) as exc:
        return _agent_failure(args, exception_issue(exc), str(exc), stage="update",
                              effect="none" if args.dry_run else "unknown")

    record: Optional[JSONDict] = None
    record_error: Optional[str] = None
    if not args.dry_run:
        try:
            record = _record_post_update_readiness(selected)
        except (OSError, RuntimeError, ValueError) as exc:
            record_error = str(exc)
    overall_healthy = record is not None and record.get("healthy") is True
    gate_healthy = (
        record is not None and _selected_tools_readiness_healthy(record, selected)
        if tools_only_readiness
        else overall_healthy
    )
    if not args.json:
        _print_update_results(results, dry_run=args.dry_run)
        if record is not None:
            _print_update_readiness(
                record, gate_healthy=gate_healthy, overall_healthy=overall_healthy,
                tools_only=tools_only_readiness,
            )
    if record_error is not None:
        print(
            f"Error: post-update readiness could not be recorded: {record_error}",
            file=sys.stderr,
        )
    elif record is not None and not gate_healthy:
        print(
            "Error: post-update readiness is unhealthy; inspect it with "
            "basaltw agent doctor --last-record",
            file=sys.stderr,
        )
    elif record is not None and not overall_healthy:
        print(
            "Warning: broader post-update readiness is unhealthy; inspect it "
            "with basaltw agent doctor --capability host --capability t3code",
            file=sys.stderr,
        )

    updates_healthy = all(result["status"] in ("planned", "updated", "current") for result in results)
    readiness_healthy = args.dry_run or gate_healthy
    healthy = updates_healthy and readiness_healthy
    if not args.json:
        return 0 if healthy else 1
    fields = {"tools": results, "readiness": record}
    if healthy:
        return write_result(success(**fields))
    if updates_healthy:
        stage = "readiness"
        effect = "none" if args.dry_run else "applied"
        error = "Post-update readiness failed. Inspect the record with agent doctor --last-record."
    else:
        stage = "update"
        effect = "none" if args.dry_run else "unknown"
        error = "An agent tool update failed"
    return write_result(failure("update_failed", record_error or error, stage=stage, effect=effect, **fields))


def _print_update_results(results: list[JSONDict], *, dry_run: bool) -> None:
    print("Agent update plan" if dry_run else "Agent update result")
    for result in results:
        tool = str(result["tool"])
        status = str(result["status"])
        location = f" at {result.get('path') or 'unknown path'}"
        if status == "planned":
            print(f"  • {tool}: {result['method']} ({result['before_version']}){location}")
        elif status in ("updated", "current"):
            print(f"  ✓ {tool}: {status} ({result['before_version']} → {result['after_version']}){location}")
        else:
            detail = str(result.get("failure", "unknown_error"))
            if result.get("returncode") is not None:
                detail += f" (exit {result['returncode']})"
            rollback = "; rollback restored" if result.get("rollback") else ""
            if result.get("rollback_failure"):
                rollback = "; rollback verification failed"
            print(f"  ✗ {tool}: {detail}{rollback}{location}")


def _print_update_readiness(
    record: JSONDict, *, gate_healthy: bool, overall_healthy: bool, tools_only: bool,
) -> None:
    label = "post-update readiness (selected tools)" if tools_only else "post-update readiness"
    print(f"  ✓ {label}: healthy" if gate_healthy else f"  ✗ {label}: UNHEALTHY")
    if tools_only and not overall_healthy:
        print("  ⚠ broader post-update readiness: UNHEALTHY")
    if not gate_healthy:
        for detail in _readiness_failure_details(record):
            print(f"      {detail}")


def _run_doctor_command(args: argparse.Namespace) -> int:
    _ensure_imports(
        "T3_CONNECT_PROBE_SECONDS", "_T3_STARTUP_WAIT_SECONDS", "_t3_readiness_expected",
        "codex_auth_warning", "describe_antigravity_auth_source", "describe_claude_auth_source",
        "inspect_t3code", "opencode_auth_summary", "repair_t3code",
    )
    requested_tools = getattr(args, "agent_doctor_tools", None)
    fix = getattr(args, "fix", False)
    wait_for_t3 = getattr(args, "wait_for_t3_startup", False)
    container_storage = getattr(args, "container_storage", False)
    connect_requested = bool(getattr(args, "t3_connect", False))
    record_requested = bool(getattr(args, "record", False))
    last_record_requested = bool(getattr(args, "last_record", False))
    all_capabilities_requested = bool(getattr(args, "all_capabilities", False))
    capabilities = list(
        AGENT_DOCTOR_CAPABILITIES
        if all_capabilities_requested
        else getattr(args, "agent_doctor_capabilities", None) or []
    )
    if (connect_requested or wait_for_t3) and "t3code" not in capabilities:
        capabilities.append("t3code")
    capabilities_explicit = bool(capabilities)
    try:
        target = _remote_agent_target(
            args,
            host_attribute="agent_doctor_host",
            username_attribute="agent_doctor_username",
        )
    except ValueError as exc:
        details = {"stage": "validate_target", "effect": "none"} if fix or record_requested else {}
        return _agent_failure(args, "invalid_input", str(exc), **details)
    if target is not None:
        remote_arguments = []
        for tool in requested_tools or []:
            remote_arguments.extend(("--tool", tool))
        if all_capabilities_requested:
            remote_arguments.append("--all-capabilities")
        else:
            for capability in capabilities:
                remote_arguments.extend(("--capability", capability))
        remote_arguments.extend(
            flag
            for flag, selected in (
                ("--fix", fix),
                ("--wait-for-t3-startup", wait_for_t3),
                ("--t3-connect", connect_requested),
                ("--container-storage", container_storage),
                ("--record", record_requested),
                ("--last-record", last_record_requested),
                ("--json", args.json),
            )
            if selected
        )
        timeout = _REMOTE_DOCTOR_TIMEOUT_SECONDS
        if wait_for_t3:
            timeout = timeout * max(1, len(capabilities)) + _T3_STARTUP_WAIT_SECONDS + (360 if fix else 0)
        if container_storage:
            timeout += 40
        if connect_requested:
            timeout += T3_CONNECT_PROBE_SECONDS
        return _run_remote_agent_lifecycle(target, "doctor", remote_arguments, timeout=timeout)
    if last_record_requested:
        if requested_tools or capabilities or fix or container_storage or wait_for_t3:
            return _agent_failure(args, "invalid_input", "--last-record cannot be combined with checks or --fix")
        return _report_last_readiness_record(args)

    if record_requested and not capabilities:
        capabilities.append("host")
        if _t3_readiness_expected(os.path.abspath(os.path.expanduser("~"))):
            capabilities.append("t3code")
    if container_storage and "host" not in capabilities:
        capabilities.append("host")
    if requested_tools:
        selected = list(requested_tools)
    elif capabilities_explicit and not all_capabilities_requested:
        selected = []
    else:
        selected = list(AGENT_DOCTOR_TOOLS if all_capabilities_requested else DEFAULT_DOCTOR_TOOLS)
    results = inspect_agent_tools(selected)
    for result in results:
        result["required"] = bool(requested_tools or result.get("installed"))
    inspectors = {
        "browser": inspect_browser_automation,
        "development": inspect_development_readiness,
        "host": lambda: inspect_host_readiness(**({"container_storage": True} if container_storage else {})),
        "t3code": lambda: (repair_t3code if fix else inspect_t3code)(
            wait_for_startup=wait_for_t3, check_connect=connect_requested,
        ),
    }
    capability_results = [inspectors[capability]() for capability in capabilities]

    record_error: Optional[str] = None
    if record_requested:
        from lib.agent.readiness import record_agent_readiness

        try:
            record_agent_readiness(
                results,
                capability_results,
                trigger="manual",
            )
        except (OSError, RuntimeError, ValueError) as exc:
            record_error = str(exc)
    if not args.json:
        print("Agent tool check")
        for result in results:
            _print_tool_check(result)
        for result in capability_results:
            _CAPABILITY_REPORTS[result["capability"]](result)
        if record_requested and record_error is None:
            print("  ✓ readiness: private record saved")
    if record_error is not None:
        print(f"Error: readiness could not be recorded: {record_error}", file=sys.stderr)

    tools_healthy = all(
        result.get("required") is False
        or (
            bool(result["installed"])
            and result.get("healthy") is not False
            and result.get("credential_healthy") is not False
        )
        for result in results
    )
    capabilities_healthy = all(bool(result["healthy"]) for result in capability_results)
    healthy = tools_healthy and capabilities_healthy and record_error is None
    if not args.json:
        return 0 if healthy else 1
    fields = {"tools": results, "capabilities": capability_results}
    if healthy:
        return write_result(success(**fields))
    if record_requested or fix:
        fields.update(stage="record" if record_error else "check", effect="unknown" if record_error else "partial")
    return write_result(failure("readiness_failed", record_error or "Inspect the requested tool and capability checks", **fields))


def _report_last_readiness_record(args: argparse.Namespace) -> int:
    from lib.agent.readiness import (
        format_agent_readiness_record,
        load_agent_readiness_record,
    )

    try:
        record = load_agent_readiness_record()
    except (OSError, RuntimeError, ValueError) as exc:
        return _agent_failure(args, "readiness_record_unavailable", str(exc))
    if record is None:
        return _agent_failure(args, "readiness_record_unavailable", "No agent readiness record is available")
    healthy = record.get("healthy") is True and record.get("current_boot") is True
    if args.json:
        return write_result(from_report(record, ok=healthy, issue="record_not_ready",
                                        error="The record does not establish readiness on this boot"))
    print(format_agent_readiness_record(record))
    return 0 if healthy else 1


def _print_tool_check(result: JSONDict) -> None:
    _ensure_imports(
        "codex_auth_warning", "describe_antigravity_auth_source",
        "describe_claude_auth_source", "opencode_auth_summary",
    )
    tool = str(result["tool"])
    if not result["installed"]:
        if result.get("required") is False:
            print(f"  • {tool}: not installed (optional inventory)")
        else:
            print(f"  ✗ {tool}: not installed")
        return
    version = result.get("version")
    if result.get("healthy") is False and not version:
        print(f"  ✗ {tool}: {result['path']} (version check failed)")
        return
    detail = f" ({version})" if version else ""
    marker = "✗" if result.get("credential_healthy") is False else "✓"
    print(f"  {marker} {tool}: {result['path']}{detail}")
    credential = result.get("credential")
    if tool == "opencode" and "credential_status" in result:
        print(f"      {opencode_auth_summary(result['credential_status'])}")
    elif credential is True:
        print("      credentials: present")
        credential_status = result.get("credential_status")
        if tool == "codex" and isinstance(credential_status, dict):
            warning = codex_auth_warning(credential_status)
            if warning:
                print(f"      warning: {warning}")
    elif tool == "opencode" and credential is False:
        print("      No standard auth file. Free models may appear without a key.")
    elif credential is False:
        print("      credentials: not found; run the tool to sign in")
    elif tool == "antigravity":
        print("      authentication: unverified; check in agy or T3 Code")
    overrides = result.get("credential_overrides")
    if tool in ("claude", "antigravity") and isinstance(overrides, list) and overrides:
        describe = (
            describe_antigravity_auth_source
            if tool == "antigravity"
            else describe_claude_auth_source
        )
        print("      warning: other credential or provider sources may apply:")
        for override in overrides:
            print(f"        {describe(override)}")


def _print_t3code_check(result: JSONDict) -> None:
    if result["healthy"]:
        print("  ✓ t3code: service, pairing, and skill checks passed (provider sessions are not tested)")
    else:
        print("  ✗ t3code: readiness checks failed")
        for check, healthy in result["checks"].items():
            if not healthy and check in result.get("required_checks", result["checks"]):
                print(f"      {check}: failed")
    if running_version := result.get("running_version"):
        print(f"      running version: {running_version}")
    for warning in result.get("warnings", []):
        print(f"      warning: {warning}")
    for fix in result.get("fixes", []):
        print(f"      repaired: {fix}")
    if connect := result.get("connect"):
        detail = str(connect["status"]).replace("_", " ")
        if enrollment := connect.get("enrollment"):
            detail += f" (enrollment {enrollment})"
        if cause := connect.get("cause"):
            detail += f" ({cause.replace('_', ' ')})"
        if connect.get("relay_client") in ("missing", "unsupported"):
            detail += f" (relay client {connect['relay_client']})"
        print(f"      T3 Connect: {detail}")
        if startup := connect.get("relay_startup"):
            family = "IPv6" if startup["address_family"] == "ipv6" else "IPv4"
            protocol = "HTTP/2" if startup["protocol"] == "http2" else "QUIC"
            route = f"{family}, {protocol}"
            if startup["ipv6_dial_failed"]:
                route += ", earlier IPv6 dial failed"
                if (reason := startup.get("ipv6_dial_error")) and reason != "other":
                    route += " — " + reason.replace("_", " ")
            print(f"      first relay registration: {startup['registration_ms']} ms ({route})")


def _print_development_check(result: JSONDict) -> None:
    if result["healthy"] and result["installed"]:
        versions = ", ".join(
            f"{name} {toolchain.get('version') or 'available'}"
            for name, toolchain in result["toolchains"].items()
            if toolchain.get("installed")
        )
        print(f"  ✓ development: {versions}")
    elif result["healthy"]:
        print("  • development: no managed toolchains detected")
    else:
        print("  ✗ development: toolchain baseline checks failed")
        for issue in result["issues"]:
            print(f"      {issue}")


def _print_host_check(result: JSONDict) -> None:
    status = str(result["status"])
    marker = (
        "✓" if status == "ok" else "⚠" if status == "warning" else "✗"
    )
    print(f"  {marker} host: {status}")
    for warning in result["warnings"]:
        print(f"      warning: {warning}")
    for error in result["errors"]:
        print(f"      error: {error}")
    _print_maintenance_results(result["maintenance"])


def _print_maintenance_results(units: JSONDict) -> None:
    """List each job's last result, and what it freed or left for a later run."""
    from lib.maintenance_results import RESTART_DECISIONS

    finished = {name: unit for name, unit in units.items() if unit["last_result"] is not None}
    if not finished:
        return
    print("      last maintenance results:")
    for name, unit in finished.items():
        completed = (unit["last_completed"] or "").replace("T", " ").replace("Z", " UTC")
        details = [completed or "time not recorded", unit["last_result"]]
        if decision := unit.get("restart_decision"):
            details.append(RESTART_DECISIONS[decision])
        if unit["reclaimed_bytes"] is not None:
            details.append(f"freed {unit['reclaimed_bytes'] / BYTES_PER_MB:,.0f} MiB")
        print(f"        {name}  {', '.join(details)}")
        for row in unit["deferred"]:
            print(f"          deferred {row['item']}: {row['reason']}")


def _print_browser_check(result: JSONDict) -> None:
    issues = result.get("issues", [])
    if result["healthy"]:
        print(f"  ✓ browser: {result['path']} (smoke test passed)")
        return
    if "launchers_unverified" in issues:
        print(
            "  ⚠ browser: launcher security is unverified in this context; "
            "host ownership may be unmapped by a user namespace. "
            "Verify numeric ownership and permissions from an authorized "
            "host context; the launcher smoke test was skipped. "
            "Do not change ownership or reinstall based on this result alone."
        )
        return
    # The first failed check explains the ones after it.
    problems = (
        (not result["installed"], "Playwright launchers are not installed"),
        (result.get("launchers_secure") is not True,
         "managed launchers have unsafe ownership, type, or permissions; inspect them and rerun the saved setup"),
        ("registration_missing" in issues,
         "agent MCP registration is missing; rerun setup with browser automation"),
        ("mcp_browser_selection_missing" in issues,
         "MCP does not select managed Chromium; rerun the saved setup"),
        ("workflow_skill_missing_or_stale" in issues,
         "managed workflow guidance is missing or stale; rerun the saved setup"),
        (not result.get("managed_defaults"),
         "managed launcher defaults are stale; rerun the saved setup"),
        ("stale_processes" in issues,
         "active MCP processes use stale defaults; restart their agent sessions"),
        (not result["smoke_test"], "local smoke test failed"),
    )
    problem = next((text for failed, text in problems if failed), "capability checks failed")
    print(f"  ✗ browser: {problem}")


_CAPABILITY_REPORTS = {
    "browser": _print_browser_check,
    "development": _print_development_check,
    "host": _print_host_check,
    "t3code": _print_t3code_check,
}
