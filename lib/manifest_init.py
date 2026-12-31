"""Infer reviewable project manifests without executing repository code."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shlex
import tempfile

from lib.lazy_imports import lazy_names
from lib.tool_results import exception_issue, exit_status, failure, success, write_result

_CI_STAGES = ("install", "build", "test")

__getattr__, _lazy = lazy_names(globals(), {
    "read_json_file": ("lib.atomic_io", "read_json_file"),
    "read_regular_file": ("lib.atomic_io", "read_regular_file"),
    "write_json_atomic": ("lib.atomic_io", "write_json_atomic"),
    "CI_STAGES": ("lib.builds.manifest", "CI_STAGES"),
    "select_package_manager": ("lib.node_project", "select_package_manager"),
    "MANIFEST_FILENAME": ("lib.project_manifest", "MANIFEST_FILENAME"),
    "load_manifest": ("lib.project_manifest", "load_manifest"),
    "parse_manifest": ("lib.project_manifest", "parse_manifest"),
    "check_t3_worktree": ("lib.t3_project", "check_t3_worktree"),
    "validate_filesystem_path": ("lib.validation", "validate_filesystem_path"),
})


KINDS = ("auto", "node-site", "node-package", "node-service", "go-service", "full-stack",
         "static", "make", "godot-web", "publishing")
GUIDE = "https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/project-tooling.md"
_SITE_TOOLS = {"vite", "astro", "react-scripts", "@angular/cli", "@sveltejs/kit"}
_SERVER_TOOLS = {"express", "fastify", "koa", "next", "nuxt", "@nestjs/core"}
_MAKEFILES = ("GNUmakefile", "makefile", "Makefile")


class UnsupportedProject(ValueError):
    """No structure can be inferred; explicit legacy CI scripts may still work."""


def _package(directory: Path) -> dict | None:
    path = directory / "package.json"
    if not os.path.lexists(path):
        return None
    data = _lazy("read_json_file")(str(path))
    if not isinstance(data, dict):
        raise ValueError(f"{path}: package metadata must be an object")
    if not isinstance(data.get("scripts", {}), dict):
        raise ValueError(f"{path}: scripts must be an object")
    for field in ("dependencies", "devDependencies"):
        if not isinstance(data.get(field, {}), dict):
            raise ValueError(f"{path}: {field} must be an object")
    return data


def _node_kind(package: dict) -> str:
    dependencies = set(package.get("dependencies", {})) | set(package.get("devDependencies", {}))
    scripts = package.get("scripts", {})
    if "electron" in dependencies:
        return "node-package"
    if dependencies & _SERVER_TOOLS and "start" in scripts:
        return "node-service"
    if dependencies & _SITE_TOOLS:
        return "node-site"
    return "node-package"


def _go_entrypoint(directory: Path) -> str | None:
    if not (directory / "go.mod").is_file():
        return None
    cmd = directory / "cmd"
    candidates = [directory]
    if not cmd.is_symlink() and cmd.is_dir():
        candidates.extend(path for path in cmd.iterdir() if not path.is_symlink() and path.is_dir())
    entries = []
    for candidate in candidates:
        for source in candidate.glob("*.go"):
            if source.name.endswith("_test.go") or source.is_symlink() or not source.is_file():
                continue
            with source.open("r", encoding="utf-8") as stream:
                if re.search(r"^\s*package\s+main\b", stream.read(64 * 1024), re.MULTILINE):
                    entries.append("." if candidate == directory else "./" + candidate.relative_to(directory).as_posix())
                    break
    if len(entries) > 1:
        raise ValueError("Multiple Go entry points found; declare the intended component build commands explicitly")
    return entries[0] if entries else None


def _step(argv: list[str], directory: str = ".") -> dict:
    return {"argv": argv, **({"directory": directory} if directory != "." else {})}


def _make_workflow(root: Path) -> dict:
    """Recognize conventional literal targets without evaluating Make syntax."""
    read_regular_file = _lazy("read_regular_file")
    for name in _MAKEFILES:
        try:
            content = read_regular_file(str(root / name), max_bytes=256 * 1024)
        except FileNotFoundError:
            continue
        targets = set(re.findall(rb"^(build|check-ci|ci|check|test) *:(?![=:])", content, re.MULTILINE))
        check = next((name for name in ("check-ci", "ci", "check", "test") if name.encode() in targets), None)
        ci = {}
        if b"build" in targets and check not in ("ci", "check-ci"):
            ci["build"] = [_step(["make", "build"])]
        if check:
            ci["test"] = [_step(["make", check])]
        return ci
    return {}


def _godot_web_proposal(root: Path) -> dict:
    """Use one unambiguous Web preset without loading the editor or project plugins."""
    project = root / "project.godot"
    if project.is_symlink() or not project.is_file():
        raise ValueError("A Godot Web project needs a regular project.godot at the repository root.")
    try:
        raw = _lazy("read_regular_file")(str(root / "export_presets.cfg"), max_bytes=256 * 1024)
    except FileNotFoundError:
        raise ValueError("Create a Web preset in Godot and save export_presets.cfg first.") from None
    presets = []
    # Godot's variant syntax is richer than INI. Read only quoted literals in
    # top-level preset sections, ignoring the matching preset.N.options blocks.
    for section in re.split(r"(?m)(?=^\[)", raw.decode("utf-8-sig")):
        if not re.match(r"^\[preset\.\d+\]\s*$", section, re.MULTILINE):
            continue
        if re.search(r'^platform\s*=\s*"Web"\s*$', section, re.MULTILINE):
            names = re.findall(r'^name\s*=\s*"([^"\\\r\n]{1,128})"\s*$', section, re.MULTILINE)
            if len(names) != 1 or names[0].startswith("-"):
                raise ValueError("Use a short, literal name for the Godot Web preset.")
            presets.append(names[0])
    if len(presets) != 1:
        raise ValueError("Expected exactly one Web preset in export_presets.cfg. Specify the export commands manually.")
    output = "exports/web"
    godot = ["godot", "--headless", "--path", "."]
    commands = [["mkdir", "-p", output], [*godot, "--import"],
                [*godot, "--export-release", presets[0], output + "/index.html"]]
    manifest = {"version": 1, "components": [
        {"name": "game", "type": "godot-web", "domain": "{{domain}}", "output": output,
         "build": [shlex.join(command) for command in commands]}],
        "ci": {"build": [_step(command) for command in commands],
               "test": [_step(["test", "-s", output + "/index.html"])]}}
    _lazy("parse_manifest")(manifest)
    return {"kind": "godot-web", "manifest": manifest, "guide": GUIDE, "guidance": [
        "Confirm Godot and matching Web export templates are installed on the build machine.",
        "Review exports/web and the site domain. CI checks the entry file. Add project tests and verify browser play.",
        "For an itch.io browser build, ZIP the contents of exports/web with index.html at the archive root."]}


def _node_workflows(directory: Path, relative: str, package: dict, guidance: list[str]) -> dict:
    from lib.node_project import node_checks

    manager = _lazy("select_package_manager")(directory, package)
    scripts = package.get("scripts", {})
    result = {"install": [_step(manager.install_command(), relative)]}
    build = next((name for name in ("build", "compile") if name in scripts), None)
    tests, omitted = node_checks(package)
    if omitted:
        guidance.append(f"{relative}: skipped possible write or watch scripts {', '.join(omitted)}. "
                        "Provide a noninteractive check:ci script and review its commands.")
    if build:
        result["build"] = [_step(manager.script_command(package, build), relative)]
    if tests:
        result["test"] = [_step(manager.script_command(package, test), relative) for test in tests]
    return result


def _node_component(directory: Path, relative: str, package: dict, kind: str, name: str = "site") -> dict | None:
    if kind == "node-package":
        return None
    prefix = "" if relative == "." else relative + "/"
    scripts = package.get("scripts", {})
    if kind == "node-service":
        start = scripts.get("start")
        if not isinstance(start, str) or not start.strip():
            raise ValueError("A Node service needs a start script; add one before initialization")
        return {"name": name, "type": "service", "domain": "{{domain}}", "port": "auto",
                "working_dir": relative, "exec": "/usr/bin/env " + _lazy("select_package_manager")(directory, package).name + " start",
                "runtime_env": {"HOST": "127.0.0.1", "PORT": "{{port}}"}}
    output = "build" if "react-scripts" in (set(package.get("dependencies", {})) | set(package.get("devDependencies", {}))) else "dist"
    build = scripts.get("build", "")
    if isinstance(build, str):
        match = re.search(r"--outDir(?:=|\s+)([A-Za-z0-9_./-]+)", build)
        if match:
            output = match[1]
    return {"name": name, "type": "static", "domain": "{{domain}}", "output": prefix + output}


def propose_manifest(repository: str = ".", *, kind: str = "auto") -> dict:
    _lazy("validate_filesystem_path")(repository, must_exist=True)
    root = Path(repository).resolve()
    if not root.is_dir():
        raise ValueError("Manifest repository must be a directory")
    if kind not in KINDS:
        raise ValueError(f"Unknown project kind: {kind}")
    if kind == "publishing":
        manifest = {"version": 1, "components": [], "publishing": {"languages": {"source": "en", "supported": ["en"]}}}
        _lazy("parse_manifest")(manifest)
        return {"kind": kind, "manifest": manifest, "guidance": [
            "Add Spanish or other communication languages explicitly; every public revision requires human review.",
            "This manifest has no deployment components; publishing accounts, reviews and jobs stay on the VM."], "guide": GUIDE}
    if kind == "make":
        return _make_proposal(root)
    if kind == "godot-web":
        return _godot_web_proposal(root)
    package = _package(root)
    go = _go_entrypoint(root)
    frontend = next(((path, metadata) for name in ("frontend", "client", "web")
                     if (path := root / name).is_dir() and not path.is_symlink() and (metadata := _package(path))
                     and _node_kind(metadata) == "node-site"), None)
    node_kind = _node_kind(package) if package else None
    inferred = "full-stack" if frontend and (go or node_kind == "node-service") else "go-service" if go else node_kind
    static = next((name for name in (".", "public", "static", "html")
                   if not (root / name).is_symlink() and not (root / name / "index.html").is_symlink()
                   and (root / name / "index.html").is_file()), None)
    selected = (inferred or ("static" if static else None)) if kind == "auto" else kind
    if not selected:
        if (root / "project.godot").is_file() and not any(os.path.lexists(root / name) for name in _MAKEFILES):
            return _godot_web_proposal(root)
        return _make_proposal(root)
    guidance = ["Review the generated commands and output paths, then commit basaltwater.json."]
    if selected != "node-package":
        guidance.append("Review routes, health checks and any persistent state or secret references before deployment.")
    components = []
    ci = {}
    if package or selected == "full-stack":
        guidance.append("Declare .node-version or .nvmrc for a reproducible Node runtime. Use basaltw node status to inspect it.")
    if package:
        ci = _node_workflows(root, ".", package, guidance)
    if selected == "go-service" or selected == "full-stack" and go:
        if not go:
            raise ValueError("A Go service needs go.mod and one package main at the root or under cmd/")
        binary = ".basaltwater/bin/app"
        components.append({"name": "app", "type": "service", "domain": "{{domain}}", "port": "auto",
                           "binary": binary, "runtime_env": {"HOST": "127.0.0.1", "PORT": "{{port}}", "LISTEN_ADDR": "127.0.0.1:{{port}}"}})
        ci.setdefault("build", []).extend([_step(["mkdir", "-p", ".basaltwater/bin"]),
                                            _step(["go", "build", "-trimpath", "-o", binary, go])])
        ci.setdefault("test", []).append(_step(["go", "test", "./..."]))
        guidance.append("Confirm the Go server honors the generated loopback host and port environment variables; adapt exec/arguments if it uses flags.")
    if selected == "full-stack":
        if not frontend:
            raise ValueError("Full-stack inference needs a Go/Node server and frontend/client/web Node site")
        if not go:
            if not package or node_kind != "node-service":
                raise ValueError("Full-stack inference needs a Go or Node server at the repository root")
            components.append(_node_component(root, ".", package, "node-service", "app"))
        directory, metadata = frontend
        relative = directory.relative_to(root).as_posix()
        for stage, steps in _node_workflows(directory, relative, metadata, guidance).items():
            ci.setdefault(stage, []).extend(steps)
        components[0]["domain"] = "api.{{domain}}"
        components.append(_node_component(directory, relative, metadata, "node-site"))
        guidance.append("The API uses api.{{domain}}; choose an API hostname or path and configure the frontend's API/base URL.")
    elif selected.startswith("node-"):
        if not package:
            raise ValueError("A Node project needs package.json")
        component = _node_component(root, ".", package, selected)
        if component:
            components.append(component)
        else:
            guidance.append("This package has CI workflows and no deployment components; do not serve its source tree as a website.")
        if selected == "node-service":
            guidance.append("Install and select Node for the service account; review its executable/PATH and loopback binding before deploying.")
    elif selected == "static":
        if static is None:
            raise ValueError("A static site needs an index.html at the root, public/, static/, or html/")
        components.append({"name": "site", "type": "static", "domain": "{{domain}}", "output": static})
        if static == ".":
            guidance.append("Review every file at the site root for public access or move the site to a dedicated output directory.")
    # Direct deploys also build their components. Keep the inferred commands in
    # CI and component hooks; CI with explicit stages does not run hooks twice.
    for component in components:
        commands = []
        component_directory = "."
        if component["name"] == "site" and selected == "full-stack":
            component_directory = frontend[0].relative_to(root).as_posix()
        for stage in ("install", "build"):
            for step in ci.get(stage, []):
                if step.get("directory", ".") != component_directory:
                    continue
                command = shlex.join(step["argv"])
                step_directory = root / step.get("directory", ".")
                if (step_directory / ".nvmrc").is_file() and "go" not in step["argv"][:1] and "mkdir" not in step["argv"][:1]:
                    command = 'if command -v nvm >/dev/null 2>&1; then nvm use; fi && ' + command
                if step.get("directory", ".") != ".":
                    command = "cd " + shlex.quote(step["directory"]) + " && " + command
                commands.append(command)
        if commands:
            component["build"] = commands
    manifest = {"version": 1, "components": components, **({"ci": ci} if ci else {})}
    _lazy("parse_manifest")(manifest)
    return {"kind": selected, "manifest": manifest, "guidance": guidance, "guide": GUIDE}


def _make_proposal(root: Path) -> dict:
    ci = _make_workflow(root)
    if not ci:
        raise UnsupportedProject("No supported project structure found. Add a Makefile target such as check-ci "
                                 "or choose --kind. See " + GUIDE)
    manifest = {"version": 1, "components": [], "ci": ci}
    _lazy("parse_manifest")(manifest)
    guidance = ["Review the Make targets and their prerequisites. Ensure Make and project tools are installed on the worker.",
                "This workflow runs CI only. Declare deployment components separately if needed."]
    if "test" not in ci:
        guidance.append("Only build was detected. Add a check-ci or test target to run checks.")
    elif "build" not in ci:
        guidance.append("Check whether the selected target also builds the project. Add ci.build if needed.")
    return {"kind": "make", "manifest": manifest, "guidance": guidance, "guide": GUIDE}


def initialize_manifest(repository: str = ".", *, kind: str = "auto", dry_run: bool = False) -> dict:
    _lazy("validate_filesystem_path")(repository, must_exist=True)
    root = Path(repository).resolve()
    manifest_filename = _lazy("MANIFEST_FILENAME")
    existing = _lazy("load_manifest")(str(root))
    if existing is not None:
        return {"status": "existing", "path": str(root / manifest_filename), "guidance": [
            "Existing manifest preserved. Run basaltw manifest check in the repository to review it."], "guide": GUIDE}
    result = propose_manifest(str(root), kind=kind)
    if result["manifest"].get("ci"):
        result["guidance"].append("After saving, run basaltw manifest ci --dry-run in the repository before executing any commands.")
    result.update(status="preview" if dry_run else "created", path=str(root / manifest_filename))
    if not dry_run:
        # Publish a complete file exclusively. Existing files, including links,
        # win a concurrent initialization and are never overwritten.
        with tempfile.TemporaryDirectory(prefix=".basaltwater-init-", dir=root) as temporary:
            source = str(Path(temporary) / manifest_filename)
            _lazy("write_json_atomic")(source, result["manifest"], mode=0o644)
            os.link(source, result["path"], follow_symlinks=False)
            fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    return result


def add_project_manifest_subparser(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("manifest", help="Survey and prepare a project, run local CI and check publishing mappings")
    commands = parser.add_subparsers(dest="manifest_command", required=True)
    for name, help_text in (
        ("survey", "Report the project's Basaltwater files, problems and next commands"),
        ("init", "Infer a manifest without executing project code"),
        ("init-publishing", "Create a Steam or itch.io publishing plan offline"),
        ("validate", "Validate basaltwater.json"),
        ("check", "Check build, CI and release mappings (offline unless --release is set)"),
        ("ci", "Execute explicit CI steps in a trusted local checkout with your environment"),
        ("live-checks", "Run the project's checks of its public services and sites, or show scheduled results"),
    ):
        command = commands.add_parser(name, help=help_text, description=help_text, allow_abbrev=False)
        command.add_argument("repository", nargs="?", default=".")
        command.add_argument("--json", action="store_true", help="Write one JSON result instead of a text report")
        if name == "init":
            command.add_argument("--kind", choices=KINDS, default="auto")
            command.add_argument("--dry-run", action="store_true", help="Preview the manifest without writing")
        elif name == "init-publishing":
            command.add_argument("--itch", help="Default itch.io game URL or owner/game")
            command.add_argument("--testing-itch", help="Separate itch.io game for Testing")
            command.add_argument("--channel", action="append", default=[], metavar="CHANNEL=ARCHIVE",
                                 help="Repeat for each build, e.g. web=game-{tag}.zip")
            command.add_argument("--steam-app", metavar="APPID", help="Steam app for the full game")
            command.add_argument("--depot", action="append", default=[], metavar="DEPOT=ARCHIVE",
                                 help="Repeat for each Steam depot, e.g. 1001=linux-{tag}.tar.gz")
            command.add_argument("--testing-branch", help="Existing Steam beta branch for Testing")
            command.add_argument("--version-branch", metavar="PATTERN", help="Version branch pattern, e.g. v{major}.{minor}.x")
            command.add_argument("--stable-line", help="Limit Default to this major.minor line, e.g. 1.10")
            command.add_argument("--unwrap", action="store_true", help="Remove one outer directory from every archive")
            command.add_argument("--dry-run", action="store_true", help="Preview the plan without writing")
        elif name == "ci":
            command.add_argument("--stage", choices=_CI_STAGES, help="Run only this stage, without prerequisites")
            command.add_argument("--dry-run", action="store_true", help="Show literal commands without executing them")
            command.add_argument("--timeout", type=int, default=3600, help="Total time in seconds (1–14400, default 3600)")
        elif name == "live-checks":
            command.add_argument("--check", action="append", default=[], metavar="NAME", help="Run only this check (repeatable)")
            command.add_argument("--dry-run", action="store_true", help="Show the checks and their intervals without running them")
            command.add_argument("--scheduled", action="store_true",
                                 help="Show the last results of every check scheduled on this machine")
        elif name == "check":
            command.add_argument("--release", metavar="TAG", help="Check mapped archives attached to a published GitHub release on origin")
            command.add_argument("--tag", help="Resolve release archive names for this tag")
            command.add_argument("--assets-dir", help="Check release archives in a repository-relative directory (requires --tag)")
            command.add_argument("--checksums", metavar="FILE", help="Verify mapped files against a SHA-256 list in --assets-dir")
            command.add_argument("--testing-only", action="store_true", help="Rehearse a tag without checking Default eligibility")
    for name, help_text in (("check-output", "Check static build references offline"),
                            ("rehearse", "Check a built site with local Nginx over a private Unix socket")):
        output = commands.add_parser(name, help=help_text, description=help_text, allow_abbrev=False)
        output.add_argument("repository", nargs="?", default=".")
        select = output.add_mutually_exclusive_group(required=True)
        select.add_argument("--component", help="Static component in basaltwater.json")
        select.add_argument("--output", help="Repository-relative directory containing the built site")
        output.add_argument("--mount", help="URL prefix (default component path or /)")
        output.add_argument("--spa", action="store_true", help="Use SPA fallback with --output (components declare their own)")
        output.add_argument("--previous", metavar="DIRECTORY", help="Compare immutable files with a previous build in the repository")
        output.add_argument("--max-total-bytes", type=int, metavar="N", help="Fail if the entire output exceeds this size")
        output.add_argument("--max-file-bytes", type=int, metavar="N", help="Fail if any built file exceeds this size")
        if name == "rehearse":
            output.add_argument("--page", action="append", default=[], metavar="/PATH",
                                help="Also check this path within the mount (repeatable)")
        else:
            output.add_argument("--require-complete", action="store_true", help="Fail on skipped documents")
        output.add_argument("--json", action="store_true", help="Write one JSON result instead of a text report")
    from lib.manifest_site_check import add_site_check_arguments
    help_text = "Check caching, compression and missing files on a deployed site"
    add_site_check_arguments(commands.add_parser("check-site", help=help_text, description=help_text, allow_abbrev=False))
    from lib.project_tests.cli import add_commands, related
    add_commands(commands)
    worktree = commands.add_parser("check-t3-worktree", help="Check sparse checkout at a committed revision")
    worktree.add_argument("repository", nargs="?", default=".")
    worktree.add_argument("--antistatic", action="store_true", help="Inspect game, Animator and translations together")
    related(worktree)
    worktree.add_argument("--ref", default="HEAD")
    worktree.add_argument("--require-file", action="append", default=[])
    worktree.add_argument("--json", action="store_true")


def run_project_manifest_command(args: argparse.Namespace) -> int:
    if args.manifest_command == "tests" or (args.manifest_command == "check-t3-worktree" and
            (getattr(args, "antistatic", False) or getattr(args, "animator", None) or getattr(args, "translations", None))):
        from lib.project_tests.cli import run_command
        return run_command(args)
    if args.manifest_command in ("ci", "check", "live-checks"):
        from lib.manifest_workflows import run_workflow_command
        return run_workflow_command(args)
    if args.manifest_command == "check-output":
        from lib.manifest_output import run_output_command
        return run_output_command(args)
    if args.manifest_command == "rehearse":
        from lib.manifest_rehearsal import run_rehearsal
        return run_rehearsal(args)
    if args.manifest_command == "check-site":
        from lib.manifest_site_check import run_site_check_command
        return run_site_check_command(args)
    if args.manifest_command == "survey":
        from lib.manifest_survey import run_survey_command
        return run_survey_command(args)
    try:
        if args.manifest_command == "init":
            result = initialize_manifest(args.repository, kind=args.kind, dry_run=args.dry_run)
        elif args.manifest_command == "init-publishing":
            from lib.manifest_publishing import initialize_publishing
            result = initialize_publishing(args.repository, itch=args.itch, testing_itch=args.testing_itch,
                                           channels=args.channel, steam_app=args.steam_app, depots=args.depot,
                                           testing_branch=args.testing_branch, version_branch=args.version_branch,
                                           stable_line=args.stable_line, unwrap=args.unwrap, dry_run=args.dry_run)
        elif args.manifest_command == "check-t3-worktree":
            result = _lazy("check_t3_worktree")(args.repository, ref=args.ref, required_files=args.require_file)
        else:
            manifest = _lazy("load_manifest")(args.repository)
            if manifest is None:
                raise ValueError("No basaltwater.json found; run basaltw manifest init")
            result = {"status": "valid", "components": len(manifest.components), "ci_stages": list(manifest.ci), "publishing": manifest.publishing, "live_checks": list(manifest.live_checks)}
        if args.json:
            return write_result(success(**result))
        elif args.manifest_command == "check-t3-worktree":
            print(f"T3 worktree at {result['commit']} uses a {result['status']} checkout.")
            if result["patterns_path"] is not None:
                print(f"Patterns file {result['patterns_path']}")
        else:
            label = "Publishing plan" if "publishing_plan" in result else "Manifest"
            print(f"{label}: {result['status']}" + (f" ({result['path']})" if "path" in result else ""))
            if "publishing_plan" in result:
                print(json.dumps(result["publishing_plan"], indent=2))
            if "manifest" in result:
                print(json.dumps(result["manifest"], indent=2))
            for instruction in result.get("guidance", []):
                print("- " + instruction)
            if "guide" in result:
                print("Guide: " + result["guide"])
        return 0
    except (OSError, ValueError) as exc:
        issue = exception_issue(exc)
        details = ({"stage": "initialize", "effect": "none" if args.dry_run or issue == "invalid_input" else "unknown"}
                   if args.manifest_command in ("init", "init-publishing") else {})
        result = failure(issue, str(exc), **details)
        if args.json:
            return write_result(result)
        print(f"Error: {exc}")
        return exit_status(result)
