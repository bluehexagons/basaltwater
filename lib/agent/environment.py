"""Concise, read-only discovery of an agent's tools and project conventions."""

from __future__ import annotations

import argparse
from collections.abc import Iterable, Sequence
import json
import os
import platform
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import urllib.parse

from desktop.browser_session import BROWSERS, supervised_browser_argv
from lib import user_paths
from lib.agent import workspace as agent_workspace
from lib.agent.browser import browser_context_inventory
from lib.agent.skill_catalog import inspect_skill_catalogs
from lib.atomic_io import read_json_file
from lib.cachyos import is_cachyos
from lib.installation_info import inspect_installation_context, inspect_installation_provenance
from lib.game_development import NATIVE_COMMANDS
from lib.tool_results import add_json_option, exception_issue, exit_status, failure, success, write_result
from lib.validation import validate_filesystem_path, validate_no_control_characters
from lib.validators import validate_host


PROJECT_FILE = "basaltwater-agent.json"
CONTAINER_ENGINES = ("podman", "docker")
TERMINAL_EDITING_TOOLS = ("vim", "rg")
MUSESCORE_EXECUTABLES = ("musescore4", "mscore4", "musescore3", "mscore3", "musescore", "mscore")
DESKTOP_APPLICATIONS = {
    "blender": {
        "workflows": ["3D model touch-ups", "3D scene editing", "background rendering", "Python scene automation"],
        "instructions": [
            "Use the native desktop for model touch-ups, material/UV edits and scene work: {launch_prefix}blender /absolute/project/model.blend. Follow the desktop skill and the project's add-on/script policy.",
            "Complete model edits autonomously: combine viewport editing with bpy, verify a saved task copy by reopening it, and report saved/exported artifacts. Human handoff is optional when requested.",
            "Render without a desktop: blender --background --disable-autoexec scene.blend --render-output /absolute/artifact/render- --render-format PNG --render-frame 1",
            "Check a small isolated Cycles CPU render: basaltw agent blender smoke --json. It retains a blend scene, PNG, settings and logs; UI and GPU readiness remain unverified.",
            "Load the blend file before output overrides; put the render action last. Record camera, frame, resolution, render engine and device.",
            "For Python scene automation, put --python-exit-code 1 before --python SCRIPT so script errors fail the command. Query Blender's Python environment. Official releases bundle Python and NumPy; the CachyOS package uses the system Python. Project virtual environments are not automatically used.",
            "Use a native desktop session to validate interactive editing; background rendering does not verify UI or GPU readiness.",
            "For glTF/GLB and OBJ/MTL, preserve materials, UVs and companion textures; reimport from a relocated export directory. When compression is required, confirm the exported file declares KHR_draco_mesh_compression and reimports.",
        ],
    },
    "krita": {
        "workflows": ["raster painting", "texture editing", "sprite touch-ups"],
        "instructions": [
            "Open project assets with {launch_prefix}krita /absolute/project/asset.kra. Preserve a layered KRA source and export the required game or web image separately.",
            "Follow the desktop skill's media reference. Verify alpha, dimensions, sprite frame boundaries and texture seams in the saved export and consuming project.",
        ],
    },
    "gimp": {
        "workflows": ["raster image editing", "image touch-ups"],
        "instructions": [
            "Open project assets with {launch_prefix}gimp /absolute/project/asset.xcf. Save editable layers as XCF and export delivery images separately; check the installed version before scripting.",
            "Follow the desktop skill's media reference. Reopen the export and check crop, alpha edges, dimensions and color appearance in the game or website.",
        ],
    },
    "inkscape": {
        "workflows": ["SVG editing", "vector asset export"],
        "instructions": [
            "Edit SVG assets with {launch_prefix}inkscape /absolute/project/asset.svg. Preserve an editable SVG and resolve linked images and fonts before delivery.",
            "If a panel forces the window beyond the desktop, hide it before input or capture. Inspect the actual window bounds and current display geometry.",
            "For repeatable object edits, discover inkscape --action-list, select existing IDs and export to a task copy with --actions/--batch-process. Verify saved SVG geometry and a fresh PNG export; CLI success alone does not verify the requested edit.",
            "Export reproducibly: inkscape /absolute/project/asset.svg --export-area-page --export-type=png --export-filename=/absolute/artifact/asset.png. Check inkscape --help for version-specific options and verify viewBox, dimensions and alpha in the consuming project.",
        ],
    },
    "freecad": {
        "workflows": ["parametric CAD", "3D model inspection"],
        "instructions": ["Preserve an FCStd task copy, constraints and linked parts. Recompute and reopen before exporting STEP/STL; check units and geometry in the consuming application."],
    },
    "kicad": {
        "workflows": ["schematic editing", "PCB inspection"],
        "instructions": ["Keep the KiCad project, schematic, board and library references together. Use the installed kicad-cli help for repeatable ERC/DRC and fabrication exports; inspect reported violations and exported layers."],
    },
    "kdenlive": {
        "workflows": ["video editing"],
        "instructions": ["Keep the editable .kdenlive project and linked media. Check profile, frame rate and render range; reopen the project and verify the completed export with ffprobe and representative frames/audio."],
    },
    "shotcut": {
        "workflows": ["video editing", "short clip touch-ups"],
        "instructions": [
            "Open a timeline with {launch_prefix}shotcut /absolute/project/clip.mlt. Keep the MLT project and its linked media; export the requested clip separately.",
            "Shotcut needs a Qt display even for --version/--help; use QT_QPA_PLATFORM=offscreen for terminal-only queries, not UI validation. For isolated tests use --appdata /absolute/private/profile --noupgrade. Check Export's From selection (Source versus Timeline) and wait for the job to finish.",
            "Follow the desktop skill's media reference. Use ffprobe to check export duration, dimensions, frame rate and codecs, then inspect representative frames and audio in the consuming project.",
        ],
    },
    "audacity": {
        "workflows": ["audio editing", "sound effect touch-ups"],
        "instructions": [
            "Edit sound effects with {launch_prefix}audacity /absolute/project/sound.wav. Save an AUP3 project and export the game's or website's required audio format separately.",
            "A title wait can match the startup splash. Inspect the document and dismiss the Welcome dialog through observed controls; prefer accessible Effect menus and Export Audio controls. Scripting is optional and disabled by default.",
            "Follow the desktop skill's media reference. Verify trim, fades, clipping, loop boundaries, sample rate and channels; unavailable desktop playback does not establish that the export lacks audio.",
        ],
    },
    "musescore": {
        "workflows": ["score inspection", "MIDI notation comparison", "sheet music export"],
        "instructions": [
            "Inspect a licensed score or MIDI task copy with {launch_prefix}{executable} /absolute/task/score.mid. Save an editable MSCZ and export review PDF/MusicXML separately; retain the exact original MIDI bytes.",
            "Check the installed version and --help before scripting. Debian's package is MuseScore 3; native CachyOS uses its repository version. QT_QPA_PLATFORM=offscreen permits terminal-only queries and exports, but does not verify desktop readiness.",
            "The tested Debian MuseScore 3.2.3 GUI crashed with --no-synthesizer; omit that flag from interactive launches. It worked for isolated offscreen exports. A title wait can match the startup splash; use --exclude-title Startup and inspect the actual document.",
            "Follow the desktop skill's media reference and docs/workstations/music-development.md guide. MIDI import derives notation: inspect quantization, voices, tempo, meter, ties and rests. A successful PDF export does not establish musical correctness or preserve original events.",
            "Keep exported artifacts and isolated preferences outside source assets. Do not bundle MuseScore's fonts, SoundFonts or samples without a separate provenance and license review.",
        ],
    },
    "ardour": {
        "workflows": ["audio production"],
        "instructions": ["Preserve the session directory, audio and plugin references. Export the intended range with explicit sample rate/channels; verify signal and clipping. Audio-device and plugin readiness need separate checks."],
    },
    "lmms": {
        "workflows": ["music production"],
        "instructions": ["Keep MMP/MMPZ sources, samples and plugin references. Export with explicit loop/range, sample rate and quality; check duration, peaks and representative playback."],
    },
    "scribus": {
        "workflows": ["page layout", "PDF production"],
        "instructions": ["Keep the editable SLA and linked images/fonts. Run document preflight, export the required PDF profile and inspect page size, bleed, fonts and rendered pages."],
    },
    "obs": {
        "workflows": ["desktop recording"],
        "instructions": ["Use a task-specific scene/profile and explicitly selected capture source. Verify a short recording's video and audio; Wayland screen selection can require portal consent. Preserve existing recordings and streaming configuration."],
    },
    "remmina": {
        "workflows": ["remote desktop connections"],
        "instructions": ["Use the project's intended connection and native protocol plugin. Test connectivity and Secret Service integration without copying credentials; installation does not create a remote desktop server."],
    },
    **{
        name: {
            "workflows": ["native browser tests", "file picker and download checks"],
            "instructions": [
                "Use the supervised browser launch with --url URL to test with a private profile and downloads.",
                "Use the task status and fresh window observations with the desktop skill before capture or input.",
            ],
        }
        for name in BROWSERS
    },
}
TOOLS = (
    "git", "gh", "codex", "claude", "opencode", "agy", "node", "npm", "yarn",
    "pnpm", "corepack", "python3", "uv", "go", "gcc", "g++", "make",
    "cmake", "godot", "godot-mono", "dotnet", "glxinfo", "apitrace", "ffmpeg", "ffprobe",
    *NATIVE_COMMANDS, "clang", "llvm-symbolizer",
    "magick", "convert", "identify", "exiftool",
    "pdfinfo", "pdftoppm", "pdftotext",
    "sox", "soxi", "arecord", "aplay", "amidi", "aconnect", "pactl", "paplay", "parecord",
    "aseqdump", "pw-cli", "pw-dump", "pw-top", "pw-play", "pw-record", "wpctl",
    *MUSESCORE_EXECUTABLES,
    *TERMINAL_EDITING_TOOLS, "jq", "aws", "basaltwater-web", "basaltwater-playwright-mcp", "butler", "steamcmd",
    *DESKTOP_APPLICATIONS,
)
DESKTOP_GUIDE = "https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/desktop-development.md"
PUBLISHING_GUIDE = "https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/game-publishing.md"
PUBLISHING_INSTRUCTIONS = [
    "Never request, read or copy publishing credentials into prompts, repositories or the controller. Tool presence does not verify provider authentication.",
    "After a completed export, use basaltw publish complete REPOSITORY ARTIFACT_SUBDIRECTORY INTERNAL_BUILD_ID, then prepare PROJECT_ID and upload ARTIFACT_ID. Upload only under the user's explicit request or standing unattended/scheduled authority.",
    "Agents may draft/translate and import unreviewed text with basaltw publish draft. Posts are optional, and a build never waits for one. Every public post revision in each destination and language requires human review. Do not alter approval records or click human review/confirmation controls.",
    "Steam default/public release and rollback remain manual on Steamworks. Steam announcements and itch.io posts currently use reviewed exports and human editor handoffs; do not claim an export published a post.",
    "Butler/SteamCMD storefront uploads and HTTPS game previews are separate publishing workflows. Use the returned destination and receipt for the selected workflow.",
]


def _publishing_instructions(native_desktop: bool) -> list[str]:
    if native_desktop:
        return [
            "This is a native CachyOS workstation for Antistatic/Godot development and testing. "
            "Use the Debian build/publishing host for final builds, release qualification and uploads.",
            "Native editor runs, project tests, sanitizer fixtures and private local previews belong here. "
            "A development binary or hardware playtest does not qualify a release SDK or publish an artifact.",
            "Publishing tools on PATH are inventory only. Storefront credentials and sign-in belong "
            "on the designated Debian publishing host, outside this workstation workflow.",
        ]
    else:
        authentication = (
            "On a Debian publishing host, use Publishing in a configured HTTPS web panel for human sign-in, "
            "or basaltw publish auth login butler / steamcmd --username BUILD_ACCOUNT in the owner's interactive terminal. "
            "Panel availability is unverified; use basaltw publish status --json for saved management state."
        )
    return [authentication, *PUBLISHING_INSTRUCTIONS]


def add_manifest_parser(commands: argparse._SubParsersAction) -> None:
    parser = commands.add_parser("manifest", help="Show tools, workspace conventions and declared deployment mappings")
    parser.add_argument("repository", nargs="?", default=".")
    add_json_option(parser)
    parser.add_argument("--project-runtime", action="store_true",
                        help="Probe the project's selected Node/npm without installs or project execution")
    parser.add_argument("--installation-context", action="store_true",
                        help="Compare invoked and managed source, receipts and observed service context")
    parser.add_argument("--managed-source", metavar="PATH",
                        help="Explicit managed source directory for installation context (implies --installation-context)")
    parser.add_argument("--capability", action="append", choices=("installation", "workspace", "skills", "browser", "desktop", "development", "publishing", "web", "workstation"),
                        help="Return only relevant discovery fields; repeat as needed")
    parser.add_argument("--application", action="append", choices=tuple(DESKTOP_APPLICATIONS),
                        help="Show only named desktop applications; repeat as needed, implies desktop scope")


def _text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise ValueError(f"{label} must be a non-empty string of at most 256 characters")
    validate_no_control_characters(value, label)
    return value


def _container_engine_inventory(repository: str, project: dict) -> dict[str, dict[str, object]]:
    """Report local engine commands without invoking engines or wrappers."""
    inventory = {}
    for name in CONTAINER_ENGINES:
        executable = shutil.which(name)
        inventory[name] = {
            "status": "available" if executable else "unavailable",
            "executable": executable,
            "argv": [executable] if executable else None,
        }
        recipe_name = project.get("container_engines", {}).get(name)
        if recipe_name is not None:
            recipe = project["recipes"][recipe_name]
            inventory[name] = {"status": "declared", "recipe": recipe_name,
                               "argv": recipe["argv"], "directory": str(Path(repository) / recipe["directory"]),
                               "readiness": "unverified", "source": project.get("source")}
    return inventory


def _required_tools(value: object) -> list[str]:
    if not isinstance(value, list) or len(value) > 100:
        raise ValueError("required tools must be an array of at most 100 executable names")
    for name in value:
        _text(name, "required tool")
        validate_filesystem_path(name)
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_+.-]*", name):
            raise ValueError("Required tools must be executable names without paths or whitespace")
    return list(dict.fromkeys(value))


def _version_check(value: object) -> dict[str, str]:
    if not isinstance(value, dict) or set(value) != {"executable", "expected"}:
        raise ValueError("Recipe version_check requires executable and expected")
    executable = _text(value["executable"], "version check executable")
    validate_filesystem_path(executable)
    if "/" not in executable:
        _required_tools([executable])
    elif not os.path.isabs(executable) and (".." in Path(executable).parts or not Path(executable).parts):
        raise ValueError("Relative version check executables must name a file below the recipe directory")
    expected = _text(value["expected"], "expected version line")
    if expected != expected.strip():
        raise ValueError("Expected version line must have no leading or trailing whitespace")
    return {"executable": executable, "expected": expected}


def _recipes(value: object, repository: str) -> dict[str, object]:
    from lib.godot_qa_prepare import parse_declaration

    if not isinstance(value, dict) or len(value) > 100:
        raise ValueError("recipes must be an object of at most 100 named workflows")
    recipes = {}
    for name, recipe in value.items():
        _text(name, "recipe name")
        if not isinstance(recipe, dict) or set(recipe) - {"description", "argv", "directory", "requires", "version_check", "godot_prepare"}:
            raise ValueError(f"Invalid recipe: {name}")
        description = _text(recipe.get("description"), "recipe description")
        argv = recipe.get("argv")
        if not isinstance(argv, list) or not 1 <= len(argv) <= 100:
            raise ValueError("Recipe argv must contain between 1 and 100 arguments")
        for argument in argv:
            _text(argument, "recipe argument")
        directory = _text(recipe.get("directory", "."), "recipe directory")
        validate_filesystem_path(directory)
        directory = os.path.normpath(directory)
        if (
            os.path.isabs(directory) or directory == ".." or directory.startswith("../")
            or os.path.commonpath([
                os.path.realpath(repository), os.path.realpath(os.path.join(repository, directory)),
            ]) != os.path.realpath(repository)
        ):
            raise ValueError("Recipe directory must remain below the repository")
        recipes[name] = {
            "description": description, "argv": argv, "directory": directory,
            "requires": _required_tools(recipe.get("requires", [])),
        }
        if "version_check" in recipe:
            recipes[name]["version_check"] = _version_check(recipe["version_check"])
        if "godot_prepare" in recipe:
            recipes[name]["godot_prepare"] = parse_declaration(recipe["godot_prepare"])
    return recipes


def load_project_environment(repository: str) -> dict[str, object]:
    """Load only explicit non-secret declarations; never infer deployment targets."""
    from desktop.playtest import declarations as playtest_declarations

    path = os.path.join(repository, PROJECT_FILE)
    try:
        data = read_json_file(path, max_bytes=64 * 1024)
    except FileNotFoundError:
        return {"source": None, "deployments": {}, "artifact_directories": [], "required_tools": [],
                "recipes": {}, "container_engines": {}, "playtests": {}}
    if (
        not isinstance(data, dict) or type(data.get("version")) is not int
        or data["version"] != 1
        or set(data) - {"version", "deployments", "artifact_directories", "required_tools",
                       "recipes", "container_engines", "playtests"}
    ):
        raise ValueError(f"{PROJECT_FILE}: expected version 1 and known fields")
    deployments = data.get("deployments", {})
    if not isinstance(deployments, dict) or len(deployments) > 100:
        raise ValueError("deployments must be an object of at most 100 branch mappings")
    for branch, mapping in deployments.items():
        _text(branch, "deployment branch")
        if branch.startswith("-") or agent_workspace._git(
            repository, ["check-ref-format", "--branch", branch], check=False,
        ).returncode != 0:
            raise ValueError(f"Invalid deployment branch: {branch}")
        if not isinstance(mapping, dict) or set(mapping) - {"environment", "provider", "region", "url"}:
            raise ValueError(f"Invalid deployment mapping for {branch}")
        _text(mapping.get("environment"), "deployment environment")
        for field in ("provider", "region"):
            if field in mapping:
                _text(mapping[field], field)
        if "url" in mapping:
            url = _text(mapping["url"], "deployment URL")
            parsed = urllib.parse.urlsplit(url)
            if (
                parsed.scheme != "https" or not validate_host(parsed.hostname or "")
                or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment
            ):
                raise ValueError("Deployment URL must use HTTPS without credentials, query or fragment")
            _ = parsed.port
    artifacts = data.get("artifact_directories", [])
    if not isinstance(artifacts, list) or len(artifacts) > 100:
        raise ValueError("artifact_directories must be an array of at most 100 paths")
    normalized = []
    for value in artifacts:
        path_value = _text(value, "artifact directory")
        validate_filesystem_path(path_value)
        path_value = os.path.normpath(path_value)
        if os.path.isabs(path_value) or path_value in (".", "..") or path_value.startswith("../"):
            raise ValueError("Artifact directories must remain below the repository")
        normalized.append(path_value)
    recipes = _recipes(data.get("recipes", {}), repository)
    engines = data.get("container_engines", {})
    if (not isinstance(engines, dict) or set(engines) - set(CONTAINER_ENGINES)
            or any(not isinstance(name, str) or name not in recipes for name in engines.values())):
        raise ValueError("container_engines must map podman/docker to declared recipe names")
    return {
        "source": path, "deployments": deployments,
        "artifact_directories": list(dict.fromkeys(normalized)),
        "required_tools": _required_tools(data.get("required_tools", [])),
        "recipes": recipes, "container_engines": engines, "playtests": playtest_declarations(data.get("playtests", {})),
    }


def _desktop_development(repository: str, *, native: bool, playtests: Iterable[str] = ()) -> dict[str, object]:
    """Advertise project-specific tasks using the existing bounded metadata reader."""
    from desktop.development import project_info
    from desktop.development_workflows import package_info

    root = Path(repository)
    project = project_info(root)
    godot = project["kind"] == "godot"
    package = root / "package.json"
    if godot and (package.exists() or package.is_symlink()):
        project["node"] = package_info(root)
    prefix = ["basaltw", "desktop", *(["--native"] if native else []), "develop"]
    target = ["--project", repository, "--json"]
    return {
        "role": {"godot": "remote-godot-development", "node": "node-development",
                 "native": "native-development"}[project["kind"]],
        "project": project,
        "intended_use": "development-and-testing", "final_build_host": "debian",
        "secondary_workflows": ["electron", "native-applications", "native-games"],
        "readiness": "unverified",
        "guide": "https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/"
                 + ("cachyos-development.md" if native else "debian-development.md"),
        "doctor_argv": [*prefix, "doctor", *target],
        "godot_editor_argv": [*prefix, "editor", *target] if godot else None,
        "godot_run_argv": [*prefix, "run", *target] if godot else None,
        "godot_import_argv": [*prefix, "import", *target] if godot else None,
        "node_script_prefix_argv": [*prefix, "node", *target] if "node" in project else None,
        "recipe_check_prefix_argv": [*prefix, "check", *target],
        "playtest_argv": {name: [*prefix, "playtest", name, *target] for name in sorted(playtests)},
        "application_prefix_argv": [*prefix, "exec", "--project", repository, "--"],
        "instructions": ("Launch explicitly in the owned logged-in KDE session from T3 or SSH. " if native else
                         "Launch through the running shared XRDP supervisor; do not guess display/bus variables. "
                         "The supervisor's PATH selects installed tools; use absolute executable paths when needed. ")
        + ("Import Godot assets before testing; bounded headless runs do not verify GPU/input. " if godot else "")
        + "Use node for a declared package script with the project's selected installed Node runtime, "
        "and check for a declared project recipe with private revision/settings evidence. "
        "Tasks retain bounded logs and status after client disconnect. "
        + ("Capture/input still require separate approved portal control. " if native else
           "Queued starts recheck the original desktop generation; started tasks have independent user-systemd ownership. ")
        + "Follow persistent desktop control states; do not "
        "change state from a task request alone. Record actual playtest outcomes "
        "separately from prerequisites and process exit status.",
    }


def _manifest_scopes(capabilities: Sequence[str]) -> set[str]:
    scopes = set(capabilities)
    if "web" in scopes:
        scopes.update(("workspace", "browser", "development"))
    return scopes


def _scoped_tool_names(scopes: set[str], desktop_applications: Iterable[str],
                       project_tools: Iterable[str]) -> set[str]:
    names = set()
    if "workspace" in scopes:
        names.update(("git", "gh"))
    if "browser" in scopes:
        names.update(("basaltwater-playwright-mcp", *BROWSERS, "node"))
    if "desktop" in scopes:
        names.update(desktop_applications)
    if "development" in scopes:
        names.update(TERMINAL_EDITING_TOOLS)
        names.update(("node", "npm", "yarn", "pnpm", "corepack", "python3", "uv", "go", "gcc", "g++",
                      "make", "cmake", "godot", "godot-mono", "dotnet", *NATIVE_COMMANDS, "clang", "llvm-symbolizer"))
        names.update(project_tools)
    if "publishing" in scopes:
        names.update(("butler", "steamcmd"))
    if scopes & {"publishing", "web"}:
        names.add("basaltwater-web")
    return names


def _project_build(root: str) -> dict:
    """Summarize explicit build declarations without including commands or environment values."""
    from lib.project_manifest import load_manifest

    check = ["basaltw", "manifest", "check", root, "--json"]
    try:
        manifest = load_manifest(root)
    except (OSError, ValueError):
        return {"status": "invalid", "check_argv": check}
    if manifest is None:
        return {"status": "absent"}
    result = {"status": "configured", "check_argv": check, "component_count": len(manifest.components),
              "declared_runtimes": manifest.build_runtimes,
              "ci_stages": {stage: len(steps) for stage, steps in manifest.ci.items()}}
    if manifest.ci:
        result["ci_preview_argv"] = ["basaltw", "manifest", "ci", root, "--dry-run", "--json"]
    return result


def inspect_environment(repository: str, *, project_runtime: bool = False,
                        installation_context: bool = False, managed_source: str | None = None,
                        capabilities: Sequence[str] = ()) -> dict[str, object]:
    from lib.godot_qa_prepare import inspect_preparation

    scopes = _manifest_scopes(capabilities)
    include_workspace = not scopes or "workspace" in scopes
    include_development = not scopes or "development" in scopes
    include_desktop = not scopes or "desktop" in scopes
    compare_installations = installation_context or managed_source is not None
    report_skill_provenance = not scopes or bool(scopes & {"installation", "skills"}) or compare_installations
    root = agent_workspace._repository_root(repository)
    project = load_project_environment(root) if include_workspace or include_development or "workstation" in scopes else {}
    project_tools = project["required_tools"] if include_development else []
    project_recipes = project["recipes"] if include_development else {}
    recipe_tools = [name for recipe in project_recipes.values() for name in recipe["requires"]]
    # Resolve the active session PATH. Do not run package-manager shims, which
    # can download tools even for --version, or inspect authentication files.
    tool_names = dict.fromkeys([*TOOLS, *project_tools, *recipe_tools])
    selected_tools = _scoped_tool_names(scopes, DESKTOP_APPLICATIONS, [*project_tools, *recipe_tools])
    if "musescore" in selected_tools:
        selected_tools.update(MUSESCORE_EXECUTABLES)
    tools = {name: shutil.which(name) for name in tool_names if not scopes or name in selected_tools}
    # Canonical project requirements resolve distro aliases without launching Qt.
    if "musescore" in tools:
        tools["musescore"] = next((tools[name] for name in MUSESCORE_EXECUTABLES if tools[name]), None)
    requirements = {
        name: {"executable": tools[name], "status": "available" if tools[name] else "missing"}
        for name in project_tools
    }
    recipes = {
        name: {**recipe, "missing_tools": [tool for tool in recipe["requires"] if not tools[tool]]}
        for name, recipe in project_recipes.items()
    }
    wsl = any(marker in platform.release().lower() for marker in ("microsoft", "wsl"))
    native_desktop = is_cachyos() and not wsl
    for name, recipe in recipes.items():
        if declaration := recipe.get("godot_prepare"):
            preparation = inspect_preparation(Path(root), declaration)
            if preparation["state"] == "needs-preparation" and not wsl and not name.startswith("-"):
                command = ["basaltw", "desktop", *(["--native"] if native_desktop else []),
                           "develop", "check", name, "--project", root, "--prepare"]
                if preparation["missing_asset_directories"]:
                    command.extend(["--asset-bundle", "/absolute/local-qa-bundle"])
                preparation["prepare_argv"] = command
            recipe["godot_preparation"] = preparation
    launch_prefix = "" if native_desktop or wsl else "basaltw desktop exec -- "
    desktop = {
        name: {**guidance,
               "instructions": [instruction.format(launch_prefix=launch_prefix, executable=tools[name])
                                for instruction in guidance.get("instructions", [])],
               "launch_argv": (
                   supervised_browser_argv(name, root, native=native_desktop)
                   if name in BROWSERS and not wsl
                   else [tools[name]] if native_desktop or wsl else ["basaltw", "desktop", "exec", "--", tools[name]]
               ),
               "desktop_backend": "wslg-unverified" if wsl else "native-session" if native_desktop else "shared-xrdp",
               "automation_command": None if wsl else "basaltw desktop --native" if native_desktop else "basaltw desktop",
               "executable": tools[name], "readiness": "unverified", "guide": DESKTOP_GUIDE}
        for name, guidance in DESKTOP_APPLICATIONS.items() if include_desktop and tools[name]
    }
    include_skills = report_skill_provenance or ("desktop" in scopes and bool(desktop))
    home = user_paths.effective_home() if include_skills or include_workspace else ""
    desktop_names = (("basaltwater-wsl-workspace",) if wsl else
                     ("basaltwater-cachyos-desktop", "basaltwater-cachyos-workstation")
                     if native_desktop else ("basaltwater-desktop",))
    skills = None
    if report_skill_provenance:
        skills = inspect_skill_catalogs(home)
    elif include_skills:
        skills = inspect_skill_catalogs(home, names=desktop_names)
    if wsl:
        for application in desktop.values():
            application["instructions"] = [
                "Run the project's Linux application command in the intended WSLg session, "
                "preserving its profiles, dependencies and render settings. WSLg readiness is unverified.",
                "Use project scripts for isolated exports/tests and verify saved artifacts. "
                "Linux GUI results do not qualify native Windows behavior or GPU performance.",
            ]
    desktop_skills = [
        entry["path"] for catalog in skills["catalogs"] for name in desktop_names
        for entry in catalog["skills"]
        if entry["name"] == name and entry["status"] not in {"unsafe", "incomplete"}
    ] if desktop and skills is not None else []
    workspace = None
    mappings = {}
    if include_workspace:
        state = agent_workspace._worktree_record(root)
        mappings = project["deployments"]
        workspace = {
            "repository": root, "branch": state["branch"], "commit": state["head"],
            "dirty": state["dirty"], "repository_root": os.path.join(home, "repos"),
            "worktree_root": os.path.join(home, agent_workspace._DEFAULT_WORKTREE_RELATIVE),
            "task_branch_pattern": "agent/TASK",
            "feature_branch_option": "--branch feature/NAME",
            "ownership": "explicit-private-record; adopt existing worktrees before cleanup",
            "legacy_browser_artifacts": os.path.join(home, ".local/state/basaltwater/playwright-mcp"),
            "artifact_directories": [
                {"path": path, "ignored": agent_workspace._git(
                    root, ["check-ignore", "-q", "--", path + agent_workspace.IGNORE_PROBE], check=False,
                ).returncode == 0}
                for path in project["artifact_directories"]
            ],
        }
    source_root = str(Path(__file__).absolute().parents[2])
    context = None
    if compare_installations:
        context = inspect_installation_context(source_root, managed_root=managed_source)
        installation = context["invoked"]
    else:
        installation = inspect_installation_provenance(source_root)
    provenance = {
        "source_revisions": context.get("source_revisions") if context else {
            "invoked": installation.get("commit"), "managed": None, "native_worker": None},
        "drift": context.get("drift") if context else None,
    }
    if report_skill_provenance and skills is not None:
        provenance.update({
            "skill_comparison_source": {key: installation.get(key) for key in ("commit", "dirty", "evidence_source")},
            "delivered_skills": [
                {"name": entry["name"], "providers": catalog["providers"], "status": entry["status"],
                 **entry.get("provenance", {})}
                for catalog in skills["catalogs"] for entry in catalog["skills"]
            ],
            "session_loaded_skill_revision": None,
        })
    publishing_plan = None
    if not scopes or "publishing" in scopes:
        from lib.manifest_publishing import discover_plan

        publishing_plan = discover_plan(Path(root))
    runtime = None
    if project_runtime:
        from lib.node_toolchain import inspect_project_node_context

        runtime = inspect_project_node_context(root)
    web_gateway = None
    if (not scopes or "web" in scopes) and tools.get("basaltwater-web"):
        web_gateway = {
            "command": tools["basaltwater-web"],
            "routes_argv": ["basaltwater-web", "routes", "--project", root, "--json"],
            "all_routes_argv": ["basaltwater-web", "routes", "--json"],
            "memory_argv": ["basaltw", "agent", "memory", "list", "--project", root, "--json"],
            "instructions": (
                "Inspect basaltwater-web routes --project . --json for managed LAN sites, previews and linked forwards "
                "recorded for this checkout, or basaltwater-web routes --json for all owned routes on this host. "
                "Check basaltw agent memory list --project . --json for private hosting notes; absence on this host "
                "does not rule out a separate LAN host."
            ),
        }
    result = {
        "schema_version": 1,
        "basaltwater": installation,
        "installation_context": context,
        "provenance": provenance,
        "host_profile": "ubuntu-wsl" if wsl else "cachyos-workstation" if native_desktop else "debian-managed",
        "tools": tools,
        "skills": skills,
        "browser": {
            "preferred_provider": "active-session",
            "readiness": "session-dependent",
            "instructions": "Follow the active agent session's browser policy. When browser work is requested in T3 Code, use preview_status and preview_open as that policy permits before concluding the browser is unavailable.",
            "managed_playwright": {
                "executable": tools["basaltwater-playwright-mcp"],
                "engine": "chromium", "context": "managed-mcp", "network_origin": "host",
                "readiness": "unverified" if tools["basaltwater-playwright-mcp"] else "not-on-path",
            },
            "contexts": browser_context_inventory(root),
        } if not scopes or "browser" in scopes else None,
        "web_gateway": web_gateway,
        "publishing": {
            "plan": publishing_plan,
            "tools": {name: tools[name] for name in ("butler", "steamcmd")},
            "readiness": "outside-host-role" if native_desktop or wsl else "unverified",
            "management_command": None if native_desktop or wsl else "basaltw publish status --json",
            "guide": PUBLISHING_GUIDE,
            "instructions": ["WSL tool presence does not provision a publishing host. "
                             "Use the designated build/publishing environment and project release procedure."]
                            if wsl else _publishing_instructions(native_desktop),
        } if not scopes or "publishing" in scopes else None,
        "desktop_applications": desktop,
        "desktop_skills": desktop_skills,
        "development": _desktop_development(root, native=native_desktop, playtests=project.get("playtests", {}))
        if not wsl and include_development else None,
        "project_runtime": runtime,
        "project_build": _project_build(root) if include_development else None,
        "workspace": workspace,
        "project_source": project.get("source"),
        "required_tools": requirements,
        "recipes": recipes,
        "deployments": mappings,
        "current_deployment": mappings.get(workspace["branch"]) if workspace else None,
        "undeclared_branches": [branch for branch in ("dev", "staging") if branch not in mappings],
        "health_command": None if wsl else "basaltw local cachyos-doctor --json" if native_desktop else "basaltw agent doctor --all-capabilities --json",
    }
    if "workstation" in scopes:
        from lib.workstation_report import inspect_workstation

        workstation = inspect_workstation(root, project)
        workstation["container_engines"] = _container_engine_inventory(root, project)
        result["workstation"] = workstation
    return result


def scoped_environment(result: dict[str, object], capabilities: list[str]) -> dict[str, object]:
    """Keep runtime provenance in every scope and omit unrelated workflow prose."""
    scopes = _manifest_scopes(capabilities)
    fields = {"schema_version", "host_profile", "basaltwater", "health_command", "project_runtime", "installation_context", "provenance"}
    project_tools = []
    if "workspace" in scopes:
        fields.update(("workspace", "project_source", "deployments", "current_deployment", "undeclared_branches"))
    if "skills" in scopes:
        fields.add("skills")
    if "workstation" in scopes:
        fields.add("workstation")
    if "browser" in scopes:
        fields.add("browser")
    if "web" in scopes:
        fields.add("web_gateway")
    if "desktop" in scopes:
        fields.update(("desktop_applications", "desktop_skills"))
    if "development" in scopes:
        fields.update(("development", "required_tools", "recipes", "project_source", "project_build"))
        project_tools.extend(result["required_tools"])
        project_tools.extend(tool for recipe in result["recipes"].values() for tool in recipe["requires"])
    if "publishing" in scopes:
        fields.add("publishing")
    tools = _scoped_tool_names(scopes, result.get("desktop_applications", {}), project_tools)
    selected = {key: value for key, value in result.items() if key in fields}
    if scopes and scopes.isdisjoint({"installation", "skills"}) and result.get("installation_context") is None:
        if provenance := selected.get("provenance"):
            selected["provenance"] = {key: provenance[key] for key in ("source_revisions", "drift")
                                      if key in provenance}
    if tools:
        selected["tools"] = {name: path for name, path in result["tools"].items() if name in tools}
    return selected


def run_manifest_command(args: argparse.Namespace) -> int:
    capabilities = list(getattr(args, "capability", None) or [])
    applications = getattr(args, "application", None)
    if applications:
        capabilities.append("desktop")
    try:
        result = inspect_environment(args.repository, project_runtime=getattr(args, "project_runtime", False),
                                     installation_context=getattr(args, "installation_context", False),
                                     managed_source=getattr(args, "managed_source", None),
                                     capabilities=capabilities)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        result = failure(exception_issue(exc), str(exc))
        if args.json:
            return write_result(result)
        print(f"Error: {exc}")
        return exit_status(result)
    if applications:
        result["desktop_applications"] = {name: app for name, app in result["desktop_applications"].items()
                                          if name in applications}
    if capabilities:
        result = scoped_environment(result, capabilities)
        if args.json:
            return write_result(success(**result))
        if set(capabilities) == {"workstation"}:
            from lib.workstation_report import format_workstation

            print(format_workstation(result["workstation"]))
            for name, engine in result["workstation"]["container_engines"].items():
                print(f"Container engine {name}: {engine['status']}" +
                      ("; " + shlex.join(engine["argv"]) if engine["argv"] else ""))
            return 0
        print("\n".join(f"{key}: {json.dumps(value)}" for key, value in result.items()))
        return 0
    if args.json:
        return write_result(success(**result))
    workspace = result["workspace"]
    if installation := result.get("basaltwater"):
        print(f"Basaltwater: {installation['version']} ({installation['commit'] or 'revision unrecorded'})")
    if context := result.get("installation_context"):
        print("Source revisions: " + ", ".join(
            name + "=" + ("unknown" if same is None else "same" if same else "different")
            for name, same in context["same_revision"].items()))
    if provenance := result.get("provenance"):
        revisions = provenance["source_revisions"] or {}
        print("Source provenance: " + ", ".join(
            f"{name}={revisions.get(name) or 'unknown'}" for name in ("invoked", "managed", "native_worker")))
        if drift := provenance.get("drift"):
            print("Source drift: " + ", ".join(
                f"{name}=" + ("unknown" if value is None else "yes" if value else "no")
                for name, value in drift.items()))
        print("Session-loaded skill revision: unknown")
        for skill in provenance["delivered_skills"]:
            print(f"Delivered skill: {skill['name']} ({', '.join(skill['providers'])}; {skill['status']}); "
                  f"bundle={skill.get('bundle_sha256') or 'unknown'}; "
                  f"delivery revision={skill.get('delivered_revision') or 'unknown'}; "
                  f"metadata={skill.get('delivery_metadata') or 'unknown'}")
    print(f"Repository: {workspace['repository']} ({workspace['branch'] or 'detached'}, {workspace['commit'][:12]})")
    print("Available tools: " + ", ".join(name for name, path in result["tools"].items() if path))
    if runtime := result.get("project_runtime"):
        selected = runtime["selection"]
        print("Project Node: " + (selected["version"] + " (" + selected["runtime_source"] + ")"
                                   if selected else "unavailable"))
        print(f"  Pin: {runtime['metadata']['pin_status']}; observed Node/npm: "
              f"{runtime['tools']['node'] or 'unknown'}/{runtime['tools']['npm'] or 'unknown'}")
        if runtime["issues"]:
            print("  Issues: " + ", ".join(runtime["issues"]))
    for catalog in result["skills"]["catalogs"]:
        print(f"Skill catalog: {catalog['path']} ({', '.join(catalog['providers'])}; session access unverified)")
        for entry in catalog["skills"]:
            print(f"  {entry['name']}: {entry['status']} — {entry['path']}")
    for name, requirement in result["required_tools"].items():
        print(f"Required tool: {name} ({requirement['status']})")
    if build := result.get("project_build"):
        print(f"Build manifest: {build['status']}")
        if build.get("ci_preview_argv"):
            print(f"  {shlex.join(build['ci_preview_argv'])}")
    for name, recipe in result["recipes"].items():
        print(f"Recipe: {name} — {recipe['description']}")
        print(f"  Directory: {recipe['directory']}; command: {shlex.join(recipe['argv'])}")
        if version := recipe.get("version_check"):
            print(f"  Declared version: {version['expected']} ({version['executable']}, unverified)")
        if recipe["missing_tools"]:
            print("  Missing tools: " + ", ".join(recipe["missing_tools"]))
        if preparation := recipe.get("godot_preparation"):
            print(f"  Godot preparation: {preparation['state']} ({preparation['project']})")
            print(f"  Import cache: {preparation['import_cache']}; GPU readiness: {preparation['gpu_readiness']}")
            if missing := preparation["missing_asset_directories"]:
                print("  Missing asset directories: " + ", ".join(missing))
            if issue := preparation.get("issue"):
                print(f"  Preparation issue: {issue}")
            if argv := preparation["prepare_argv"]:
                print(f"  Prepare and check: {shlex.join(argv)}")
    for name, application in result["desktop_applications"].items():
        print(f"Desktop: {name} — {', '.join(application['workflows'])} (readiness unverified)")
        for instruction in application.get("instructions", []):
            print(f"  {instruction}")
    if result["desktop_applications"]:
        print(f"Desktop guide: {DESKTOP_GUIDE}")
        for path in result["desktop_skills"]:
            print(f"Desktop skill: {path}")
    if development := result.get("development"):
        print(f"Development: {development['role']} (readiness unverified)")
        print(f"  Project check: {shlex.join(development['doctor_argv'])}")
        for name, argv in development["playtest_argv"].items():
            print(f"  Playtest {name}: {shlex.join(argv)}")
        print(f"  {development['instructions']}")
    publishing = result["publishing"]
    installed = [name for name, path in publishing["tools"].items() if path]
    qualification = "outside this development/testing role" if publishing["readiness"] == "outside-host-role" else "readiness and authentication unverified"
    print("Publishing tools: " + (", ".join(installed) if installed else "none on PATH") + f" ({qualification})")
    if plan := publishing.get("plan"):
        print(f"Publishing plan: {plan['status']}")
        if plan.get("check_argv"):
            print(f"  {shlex.join(plan['check_argv'])}")
    if installed:
        print(f"Publishing guide: {publishing['guide']}")
        for instruction in publishing["instructions"]:
            print(f"  {instruction}")
    print(f"Worktrees: {workspace['worktree_root']} (agent/TASK)")
    browser = result["browser"]
    print(f"Browser: {browser['instructions']}")
    print(f"Managed Playwright: {browser['managed_playwright']['readiness']}")
    if gateway := result.get("web_gateway"):
        print(f"Web gateway: {shlex.join(gateway['routes_argv'])} | {shlex.join(gateway['all_routes_argv'])}")
    print(f"Legacy browser artifacts: {workspace['legacy_browser_artifacts']} (directory convention; not a browser capability)")
    for artifact in workspace["artifact_directories"]:
        print(f"Artifact directory: {artifact['path']} ({'ignored' if artifact['ignored'] else 'not ignored'})")
    for branch, mapping in result["deployments"].items():
        details = ", ".join(str(mapping[field]) for field in ("provider", "region", "url") if field in mapping)
        print(f"Deploy: {branch} -> {mapping['environment']}" + (f" ({details})" if details else ""))
    if result["undeclared_branches"]:
        print("Deployment mapping unknown: " + ", ".join(result["undeclared_branches"]) + f"; declare in {PROJECT_FILE}")
    health = result['health_command'] or 'platform host diagnostics not provisioned'
    print(f"Health: {health} (tool presence is not a health or authentication check)")
    return 0
