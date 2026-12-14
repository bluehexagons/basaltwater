"""Small host capability context for fresh agent threads, independent of Git."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import platform
import shutil
import sys

from desktop.browser_session import BROWSERS

from lib import agent_workspace
from lib.agent_skill_catalog import inspect_skill_catalogs, installed_skill_names
from lib.agent_environment import DESKTOP_APPLICATIONS, MUSESCORE_EXECUTABLES, TERMINAL_EDITING_TOOLS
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
}


def add_context_parser(commands: argparse._SubParsersAction) -> None:
    parser = commands.add_parser("context", help="Concise host features and help routes for new agent threads (no Git required)")
    parser.add_argument(
        "--antigravity-skills", action="store_true",
        help="Print a proposed skills.json for current managed ~/.agents skills without writing it "
             "(with --json, see the manifest field)",
    )
    parser.add_argument("--json", action="store_true", help="Output structured discovery observations")


def _antigravity_skills() -> dict[str, object]:
    """Suggest an explicit allowlist without reading or changing provider settings."""
    home = agent_workspace._effective_home()
    root = Path(home) / ".agents" / "skills"
    if not root.is_absolute():
        raise ValueError("Antigravity requires an absolute skill directory")
    catalogs = inspect_skill_catalogs(home)["catalogs"]
    names = sorted(
        skill["name"] for catalog in catalogs if catalog["path"] == str(root)
        for skill in catalog["skills"] if skill["status"] == "current"
    )
    if not names:
        return failure("unavailable", "No current managed skills in ~/.agents/skills. "
                       "Check basaltw agent manifest . --capability skills --json or refresh setup.")
    return success(manifest={"entries": [{"path": str(root), "include_only": names}]})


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
    result = {
        "schema_version": 1,
        "host_profile": host,
        "tools_on_path": {group: [name for name in names if shutil.which(name)]
                          for group, names in TOOL_GROUPS.items()},
        "help_routes": routes,
        "readiness": "unverified",
        "instructions": "Use relevant features under the active task and session policy. PATH presence and installed guidance do not verify authentication, services, loaded skills, browser tools, or desktop consent. CLI routes describe commands, not provisioned services. In T3, use its live tools for delegation, schedules and browser work as session policy directs.",
        "details_command": "basaltw agent manifest --help",
        "guide": GUIDE,
    }
    home = agent_workspace._effective_home()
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
    antigravity = getattr(args, "antigravity_skills", False)
    try:
        result = _antigravity_skills() if antigravity else success(**inspect_context(detailed=args.json))
    except (OSError, RuntimeError, ValueError) as exc:
        result = failure(exception_issue(exc), str(exc))
    if args.json:
        return write_result(result)
    if not result["ok"]:
        print(f"Error: {result['error']}", file=sys.stderr)
        return exit_status(result)
    if antigravity:
        print(json.dumps(result["manifest"], indent=2))
        return 0
    print(f"Basaltwater agent context: {result['host_profile']} (readiness unverified)")
    for group, names in result["tools_on_path"].items():
        print(f"PATH {group}: {', '.join(names) or 'none observed'}")
    print("Skill entrypoints: " + (", ".join(result["guidance_entrypoints"]) or "none observed"))
    routes = result["help_routes"]
    print(f"Help: {routes['agent operations index']} | {result['details_command']} | {routes['full feature index']}")
    for purpose in ("host and selected T3 diagnostics", "host and managed T3 diagnostics"):
        if purpose in routes:
            print(f"Host diagnostics: {routes[purpose]}")
    print("Skill paths, bundle status, and all help routes: basaltw agent context --json")
    return 0
