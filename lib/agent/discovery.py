"""Small host capability context for fresh agent threads, independent of Git."""

from __future__ import annotations

import argparse
import os
import platform
import shutil

from desktop.browser_session import BROWSERS

from lib import user_paths
from lib.agent.resources import inspect_compute_summary
from lib.agent.storage_inventory import _mounts
from lib.agent.skill_catalog import inspect_skill_catalogs, installed_skill_names
from lib.agent.environment import DESKTOP_APPLICATIONS, MUSESCORE_EXECUTABLES, TERMINAL_EDITING_TOOLS
from lib.cachyos import is_cachyos
from lib.tool_results import exception_issue, exit_status, failure, success, write_result


GUIDE = "https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/agent-environment.md"
TOOL_GROUPS = {
    "agents": ("codex", "claude", "opencode", "agy", "gh", "t3code", "t3"),
    "development": ("git", *TERMINAL_EDITING_TOOLS, "node", "npm", "pnpm", "python3", "uv", "go",
                    "gcc", "clang", "godot", "dotnet"),
    "containers": ("podman", "docker"),
    "assets": tuple(dict.fromkeys((*DESKTOP_APPLICATIONS, *MUSESCORE_EXECUTABLES,
                                  "ffmpeg", "ffprobe", "magick", "convert", "exiftool"))),
    "browser": ("basaltwater-playwright-mcp", *BROWSERS),
    "web": ("basaltwater-web",),
}


def add_context_parser(commands: argparse._SubParsersAction) -> None:
    parser = commands.add_parser("context", help="Concise host features and help routes for new agent threads (no Git required)")
    parser.add_argument("--json", action="store_true", help="Output structured discovery observations")


def _large_file_directories(username: str) -> list[str]:
    """Return the directories that --storage-use made on data disks for this account."""
    try:
        # A stalled network mount must not delay the summary.
        mounts = sorted(path for path, kind in _mounts().items() if kind in {"ext4", "xfs", "btrfs"})
    except (OSError, ValueError):
        return []
    return [os.path.join(mount, username) for mount in mounts
            if os.path.isdir(os.path.join(mount, ".basaltwater", "home", username))
            and os.access(os.path.join(mount, username), os.W_OK)]


def inspect_context(*, detailed: bool = True) -> dict[str, object]:
    """Observe PATH and known skill bundles without executing installed tools."""
    system = platform.system().lower()
    wsl = system == "linux" and any(part in platform.release().lower() for part in ("microsoft", "wsl"))
    cachyos = system == "linux" and not wsl and is_cachyos()
    try:
        distribution = platform.freedesktop_os_release().get("ID", "unknown") if system == "linux" else system
    except OSError:
        distribution = "unknown"
    host = f"{distribution}-wsl" if wsl else "cachyos-workstation" if cachyos else distribution
    routes = {
        "full feature index": "basaltw --help",
        "agent operations index": "basaltw agent --help",
        "project tools, recipes, deployment declarations": "basaltw agent manifest --help",
        "project setup files and drift": "basaltw manifest survey --help",
        "private project notes and todos": "basaltw agent memory --help",
        "owned Git worktrees": "basaltw agent workspace --help",
        "independent persistent tasks": "basaltw agent tasks --help",
        "model recommendations and outcome records": "basaltw agent models --help",
        "resource limits and pressure": "basaltw agent resources --help",
        "container capacity and storage": "basaltw agent containers --help",
        "generated artifact cleanup": "basaltw agent storage --help",
        "render comparisons and project checks": "basaltw agent visuals --help",
        "graphics prerequisites": "basaltw agent graphics --help",
        "Node runtime selection": "basaltw node --help",
    }
    if cachyos:
        routes["native KDE applications and development tasks"] = "basaltw desktop --native --help"
        routes["host and selected T3 diagnostics"] = "basaltw local cachyos-doctor --help"
    elif distribution == "debian" and not wsl:
        routes["managed desktop"] = "basaltw desktop --help"
        routes["host and managed T3 diagnostics"] = "basaltw agent doctor --help"
    try:
        compute = inspect_compute_summary()
    except (OSError, ValueError, RuntimeError):
        compute = {
            "cpu_budget": None,
            "memory_total_bytes": None,
            "memory_available_bytes": None,
            "effective_memory_bytes": None,
            "recommended_parallel_jobs": 1,
            "parallel_tests_recommended": False,
            "constraint_reasons": ["resource summary unavailable"],
            "guidance": "Prefer serial tests and builds (JOBS=1) until host resources are verified.",
            "summary_line": "unavailable — prefer serial tests/builds (JOBS=1)",
        }
    tools_on_path = {group: [name for name in names if shutil.which(name)]
                     for group, names in TOOL_GROUPS.items()}
    if tools_on_path["web"]:
        routes["managed LAN HTTPS sites, previews and forwards"] = "basaltwater-web --help"
    result = {
        "schema_version": 1,
        "host_profile": host,
        "compute_resources": compute,
        "tools_on_path": tools_on_path,
        "help_routes": routes,
        "readiness": "unverified",
        "instructions": "Use relevant features under the active task and session policy. Check compute_resources before running parallel tests or builds; stay serial (JOBS=1) on constrained hosts. PATH presence and installed guidance do not verify authentication, services, loaded skills, browser tools, or desktop consent. CLI routes describe commands, not provisioned services. In T3, use its live tools for delegation, schedules and browser work as session policy directs.",
        "details_command": "basaltw agent manifest --help",
        "guide": GUIDE,
    }
    home = user_paths.effective_home()
    if system == "linux":
        result["large_file_directories"] = _large_file_directories(os.path.basename(home))
    if not detailed:
        result["guidance_entrypoints"] = installed_skill_names(home)
        return result
    inventory = inspect_skill_catalogs(home)
    skills: dict[str, list[dict[str, str]]] = {}
    issues = 0
    for catalog in inventory["catalogs"]:
        for entry in catalog["skills"]:
            if entry["status"] in {"unsafe", "incomplete"}:
                issues += 1
                continue
            skills.setdefault(entry["name"], []).append({"path": entry["path"], "status": entry["status"]})
    result.update(installed_guidance=dict(sorted(skills.items())), unusable_guidance_count=issues)
    return result


def run_context_command(args: argparse.Namespace) -> int:
    try:
        result = inspect_context(detailed=args.json)
    except (OSError, RuntimeError, ValueError) as exc:
        result = failure(exception_issue(exc), str(exc))
        if args.json:
            return write_result(result)
        print(f"Error: {exc}")
        return exit_status(result)
    if args.json:
        return write_result(success(**result))
    print(f"Basaltwater agent context: {result['host_profile']} (readiness unverified)")
    compute = result.get("compute_resources")
    if isinstance(compute, dict) and isinstance(compute.get("summary_line"), str):
        print(f"Resources: {compute['summary_line']}")
    if result.get("large_file_directories"):
        print(f"Large files: {', '.join(result['large_file_directories'])}")
    for group, names in result["tools_on_path"].items():
        print(f"PATH {group}: {', '.join(names) or 'none observed'}")
    print("Skill entrypoints: " + (", ".join(result["guidance_entrypoints"]) or "none observed"))
    routes = result["help_routes"]
    print(f"Help: {routes['agent operations index']} | {result['details_command']} | {routes['full feature index']}")
    for purpose in ("host and selected T3 diagnostics", "host and managed T3 diagnostics"):
        if purpose in routes:
            print(f"Host diagnostics: {routes[purpose]}")
    if result["tools_on_path"].get("web"):
        print("Web gateway: basaltwater-web routes --project . --json | basaltwater-web --help")
    print("Skill paths, bundle status, and all help routes: basaltw agent context --json")
    return 0
