"""Survey a checkout's Basaltwater files, compare them with the project and name the next command.

The survey reads files and asks Git about paths. It never runs project code.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterator
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
from urllib.parse import unquote, urlsplit

from lib.agent.workspace import IGNORE_PROBE, _repository_root
from lib.atomic_io import read_json_file, read_regular_file
from lib.tool_results import exception_issue, exit_status, failure, success, write_result

GUIDE = "https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/project-standards.md#adopt-only-what-helps"
# Each file is optional. The reason helps a reader leave out the ones a project has no use for.
FILES = {
    "instructions": ("AGENTS.md", "Agents need the project's own rules and a link to its commands."),
    "build": ("basaltwater.json", "A Basaltwater worker should build pushes, or setup should deploy the project."),
    "recipes": ("basaltwater-agent.json", "Agents need checks, tools or output paths that the project's scripts do not make obvious."),
    "t3": ("t3.json", "People start project commands from T3 Code, or its new worktrees need preparation."),
    "publishing": (".basaltwater/publishing.json", "A publishing VM sends GitHub release archives to itch.io or Steam."),
    "cleanup": (".basaltwater/cleanup.json", "Builds or captures pile up here and agents should know which are disposable."),
}
# Publishing writes this record beside the reviewed plan. It must stay out of Git.
PRIVATE_STATE = ".basaltwater/publishing-complete.json"
_IGNORE_STATE = "Ignore /.basaltwater/* and add an exception such as !/.basaltwater/cleanup.json for each reviewed file."
_CLAUDE_FILES = ("CLAUDE.md", ".claude/CLAUDE.md", "CLAUDE.local.md")
# Ignored directories that hold dependencies, caches or a person's settings.
_NOT_OUTPUT = {".godot", ".venv", "venv", "node_modules", "__pycache__",
               ".claude", ".gemini", ".opencode", ".idea", ".vscode"}
_INTERPRETERS = {"python", "python3", "node", "bash", "sh", "fish"}
_OTHER_PACKAGE = {"--if-present", "-w", "--workspace", "--workspaces", "-ws", "--prefix", "-C", "--dir",
                  "-r", "--recursive", "-F", "--filter"}
_MAX_TEXT = 1024 * 1024
_MAX_LISTED = 20


def _git_paths(root: Path, *arguments: str, stdin: str | None = None) -> set[str]:
    result = subprocess.run(["git", "-C", str(root), *arguments], input=stdin, capture_output=True,
                            encoding="utf-8", errors="surrogateescape", timeout=30)
    # check-ignore exits 1 when it has nothing to list.
    if result.returncode not in (0, 1):
        raise RuntimeError(result.stderr.strip() or "Git could not read this checkout")
    return set(filter(None, result.stdout.split("\0")))


def _tracked(root: Path, paths: list[str]) -> set[str]:
    """Tracked files at or below these paths."""
    return _git_paths(root, "--literal-pathspecs", "ls-files", "-z", "--", *paths) if paths else set()


def _ignored(root: Path, paths: list[str]) -> set[str]:
    """Paths that Git ignores, whether or not they exist."""
    if not paths:
        return set()
    try:
        return _git_paths(root, "check-ignore", "-z", "--stdin", stdin="\0".join(paths))
    except RuntimeError:
        # Git rejects the whole list if one path is behind a symlink or in a submodule.
        return set().union(*(_ignored(root, [path]) for path in paths)) if len(paths) > 1 else set()


def _ignored_directories(root: Path, directories: list[str]) -> set[str]:
    return {path.removesuffix(IGNORE_PROBE) for path in _ignored(root, [path + IGNORE_PROBE for path in directories])}


def _absent(root: Path, paths: list[str]) -> list[str]:
    """Missing paths, except in submodules and where a sparse checkout leaves tracked files out."""
    return [path for path in paths if not (root / path).exists() and not _left_out(root, path)]


def _left_out(root: Path, path: str) -> bool:
    if path.startswith(("/", "../")):
        return False
    entries = _git_paths(root, "--literal-pathspecs", "ls-files", "-t", "-z", "--", path)
    if any(entry.startswith("S ") for entry in entries):
        return True
    parent = next(parent.as_posix() for parent in Path(path).parents if (root / parent).exists())
    # Git lists a submodule as one entry with the directory's own name.
    return parent != "." and parent in _tracked(root, [parent])


def _package_scripts(root: Path, directory: Path) -> dict | None:
    """Scripts of the package that a command in this directory would use."""
    for current in (directory, *directory.parents):
        if (current / "package.json").is_file():
            package = read_json_file(str(current / "package.json"))
            scripts = package.get("scripts", {}) if isinstance(package, dict) else {}
            return scripts if isinstance(scripts, dict) else {}
        if current == root:
            break
    return None


def _command_problem(root: Path, directory: str, argv: list[str]) -> str | None:
    """Explain a command that names a missing package script or source file, or return None."""
    argv = list(argv)
    while argv:
        if re.match(r"[A-Za-z_][A-Za-z0-9_]*=", argv[0]) or argv[0] in ("env", "corepack"):
            argv = argv[1:]
        elif argv[:3] == ["basaltw", "node", "exec"] and "--" in argv:
            argv = argv[argv.index("--") + 1:]
        else:
            break
    if not argv:
        return None
    program, *rest = argv
    if program in ("npm", "pnpm", "yarn"):
        own = rest[:rest.index("--")] if "--" in rest else rest
        if any(argument.split("=", 1)[0] in _OTHER_PACKAGE for argument in own):
            return None
        script = None
        if own[:1] == ["test"]:
            script = "test"
        elif len(own) > 1 and own[0] in ("run", "run-script") and program != "yarn":
            script = own[1]  # yarn run also starts installed programs.
        if script is None or script.startswith("-"):
            return None
        scripts = _package_scripts(root, root / directory)
        if scripts is None:
            return f"{program} has no package.json in {directory}"
        return None if script in scripts else f"package.json has no {script!r} script"
    if "/" in program:
        name = program
    elif program in _INTERPRETERS and rest and not rest[0].startswith("-") and Path(rest[0]).suffix:
        name = rest[0]
    else:
        return None
    path = os.path.normpath(os.path.join(directory, name))
    if os.path.isabs(name) or path.startswith("../") or not _absent(root, [path]) or _ignored(root, [path]):
        return None  # A missing file that Git ignores is usually a build product.
    return f"{path} does not exist"


def _shell_commands(line: str) -> Iterator[list[str]]:
    """Yield the plain commands of a shell line and stop once its directory is uncertain."""
    if "\\" in line:
        return  # Windows paths and escapes read differently in each shell.
    lexer = shlex.shlex(line.replace("\n", ";"), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    commands: list[list[str]] = [[]]
    redirect = False
    try:
        for token in lexer:
            if set(token) <= set("();<>|&"):
                redirect = bool(set(token) & set("<>"))
                if not redirect:
                    commands.append([])
            elif not redirect:
                commands[-1].append(token)
            else:
                redirect = False
    except ValueError:
        return  # Another shell's quoting. Its commands need a person to read them.
    for command in commands:
        if command[:1] in (["cd"], ["pushd"]):
            return
        if command and not any(character in token for token in command for character in "$`*?[{~"):
            yield command


def _missing_links(root: Path, name: str, text: str) -> list[str]:
    prose = re.sub(r"(?ms)^\s*(```|~~~).*?^\s*\1|`[^`\n]*`|<!--.*?-->", "", text)
    targets = []
    for quoted, plain in re.findall(r"\]\(\s*(?:<([^>\n]+)>|([^)\s]+))", prose):
        try:
            link = urlsplit(quoted or plain)
        except ValueError:
            continue  # A placeholder address, such as one with [host] in it.
        if not (link.scheme or link.netloc or link.path.startswith("/")) and link.path:
            targets.append(os.path.normpath(os.path.join(os.path.dirname(name), unquote(link.path))))
    missing = _absent(root, [path for path in dict.fromkeys(targets) if not path.startswith("..")])
    ignored = _ignored(root, missing)  # Private notes and build output.
    return [path for path in missing if path not in ignored]


def _instructions(root: Path) -> dict | None:
    found = [name for name in ("AGENTS.md", *_CLAUDE_FILES) if (root / name).is_file()]
    if not found:
        return None
    findings = []
    texts = {}
    for name in found:
        target = (root / name).resolve()
        if not target.is_relative_to(root):
            findings.append(f"{name} is a symlink to a file outside the checkout, so other checkouts lack its rules.")
            continue
        texts[name] = read_regular_file(str(target), max_bytes=_MAX_TEXT).decode("utf-8", errors="replace")
        # A link is resolved from the directory of the file that holds it.
        if missing := _missing_links(root, target.relative_to(root).as_posix(), texts[name]):
            findings.append(f"{name} links to missing files: " + ", ".join(missing[:_MAX_LISTED]))
    claude = [name for name in found if name != "AGENTS.md"]
    if "AGENTS.md" not in found:
        findings.append("Codex and other agents read AGENTS.md. Move shared rules there and import it from CLAUDE.md.")
    elif claude and not any(
        (root / name).resolve() == (root / "AGENTS.md").resolve()
        or re.search(r"(?m)(?:^|\s)@(?:\.{1,2}/)*AGENTS\.md\b", texts.get(name, "")) for name in claude
    ):
        findings.append(f"Claude Code loads {', '.join(claude)} and skips AGENTS.md. Import it with an @AGENTS.md line or keep one file.")
    return {"files": found, "findings": list(dict.fromkeys(findings))}


def _build(root: Path) -> dict | None:
    from lib.manifest_workflows import review_build
    from lib.project_manifest import load_manifest

    manifest = load_manifest(str(root))
    if manifest is None:
        return None
    details, findings = review_build(root, manifest)
    commands = [(f"ci.{stage} step {index}", step.directory, step.argv)
                for stage, steps in manifest.ci.items() for index, step in enumerate(steps, 1)]
    commands += [(f"{component.name} build", ".", command) for component in manifest.components
                 for line in component.build for command in _shell_commands(line)]
    for item in details["components"]:
        built = [path for path in item.get("artifacts", []) if item["hooks"] and path != "."]
        kept = _ignored(root, built) | _ignored_directories(root, built)
        findings += [f"Git does not ignore {path}, which {item['name']} builds." for path in built
                     if path not in kept and not _tracked(root, [path])]
    action = ["ci", str(root), "--dry-run"] if manifest.ci else ["check", str(root)]
    return {"ci_stages": details["ci_stages"],
            "components": [f"{item['name']} ({item['type']})" for item in details["components"]],
            "missing_tools": [name for name in details["ci_programs"] if not shutil.which(name)],
            "findings": findings + _command_findings(root, commands),
            "next_argv": ["basaltw", "manifest", *action, "--json"]}


def _command_findings(root: Path, commands: list[tuple[str, str, list[str]]]) -> list[str]:
    return [f"{label}: {problem}." for label, directory, argv in commands
            if (problem := _command_problem(root, directory, argv))]


def _recipes(root: Path) -> dict | None:
    from lib.agent.environment import load_project_environment

    project = load_project_environment(str(root))
    if project["source"] is None:
        return None
    recipes = project["recipes"]
    findings = _command_findings(root, [(f"Recipe {name}", recipe["directory"], recipe["argv"])
                                        for name, recipe in recipes.items()])
    outputs = project["artifact_directories"]
    ignored = _ignored_directories(root, outputs)
    findings += [f"Git does not ignore {path}, which artifact_directories lists as output."
                 for path in outputs if path not in ignored]
    tools = {*project["required_tools"], *(tool for recipe in recipes.values() for tool in recipe["requires"])}
    return {"recipes": sorted(recipes), "missing_tools": sorted(tool for tool in tools if not shutil.which(tool)),
            "findings": findings,
            "next_argv": ["basaltw", "agent", "manifest", str(root), "--capability", "development", "--json"]}


def _t3(root: Path) -> dict | None:
    from lib.t3_project import _read_project_config

    try:
        config = _read_project_config(read_regular_file(str(root / "t3.json"), max_bytes=_MAX_TEXT))
    except FileNotFoundError:
        return None
    if not isinstance(config, dict):
        raise ValueError("t3.json must be a JSON object")
    actions = config.get("scripts", [])
    if not isinstance(actions, list) or any(
        not isinstance(action, dict) or any(not isinstance(action.get(key), str) or not action[key].strip()
                                            for key in ("name", "command")) for action in actions
    ):
        raise ValueError("t3.json scripts must be a list of actions with a name and a command")
    findings = _command_findings(root, [(f"Action {action['name']}", ".", command) for action in actions
                                        for command in _shell_commands(action["command"])])
    patterns = config.get("worktreeSparsePatternsPath")
    for key in ("worktreeSparsePatternsPath", "iconPath"):
        value = config.get(key)
        if isinstance(value, str) and "://" not in value and _absent(root, [os.path.normpath(value.strip())]):
            findings.append(f"{key} names a missing file: {value}")
    return {"actions": [action["name"] for action in actions],
            "prepares_worktrees": any(action.get("runOnWorktreeCreate") is True for action in actions),
            "findings": findings,
            **({"next_argv": ["basaltw", "manifest", "check-t3-worktree", str(root), "--json"]} if patterns else {})}


def _publishing(root: Path) -> dict | None:
    from lib.manifest_publishing import STAGES, check_publishing

    findings: list[str] = []
    rows = check_publishing(root, None, None, [], findings, checksums=None, testing_only=False)
    if not rows:
        return None
    used = {row["stage"] for row in rows}
    return {"stages": [stage for stage in (*STAGES, "advanced") if stage in used], "findings": findings,
            "next_argv": ["basaltw", "manifest", "check", str(root), "--json"]}


def _cleanup(root: Path) -> dict | None:
    from lib.agent.project_cleanup import read_cleanup_policy

    policy = read_cleanup_policy(str(root))
    if policy is None:
        return None
    findings = []
    for rule in policy["rules"]:
        if rule["strategy"] == "script":
            findings += _command_findings(root, [(f"Rule {rule['name']} {mode}", ".", rule[mode])
                                                 for mode in ("preview", "apply")])
        elif rule["strategy"] == "generated":
            tracked = _tracked(root, rule["paths"])
            if held := [path for path in rule["paths"] if any(name.startswith(path + "/") for name in tracked)]:
                findings.append(f"Rule {rule['name']} cannot run while Git tracks files in {', '.join(held)}.")
    named = [*policy["preserve"], *(path for rule in policy["rules"] for path in [*rule["paths"], rule.get("archive")] if path)]
    return {"rules": [f"{rule['name']} ({rule['strategy']})" for rule in policy["rules"]],
            "unlisted_output": _output_directories(root, named), "findings": findings,
            "next_argv": ["basaltw", "agent", "storage", "project", str(root), "--json"]}


def _output_directories(root: Path, named: list[str]) -> list[str]:
    """Top-level directories that Git ignores and a policy does not name, except known kinds that are not output."""
    from lib.agent.project_cleanup import _PROTECTED

    names = sorted(entry.name for entry in os.scandir(root) if entry.is_dir(follow_symlinks=False)
                   and entry.name not in {*_NOT_OUTPUT, *_PROTECTED}
                   and not entry.name.endswith(("cache", ".egg-info")))
    covered = {path.split("/", 1)[0] for path in named}
    ignored = _ignored_directories(root, names)
    return [name for name in names if name in ignored and name not in covered][:_MAX_LISTED]


def _node(root: Path) -> dict | None:
    from lib.node_project import node_checks
    from lib.node_toolchain import SUPPORTED_NODE_RANGE, is_supported_node, project_requirements, satisfies

    if not (root / "package.json").is_file():
        return None
    pin, source, engines = project_requirements(str(root))
    findings = [] if pin else ["No .node-version or .nvmrc. Pin the Node release that the project tests with."]
    if release := re.fullmatch(r"v?(\d+)(?:\.(\d+))?(?:\.(\d+))?", pin or ""):
        # A partial pin selects the newest matching release.
        latest = tuple(int(part or 999) for part in release.groups())
        if not is_supported_node(".".join(map(str, latest))):
            findings.append(f"basaltw node cannot select {pin}. It supports {SUPPORTED_NODE_RANGE}.")
        # Another release of a partial pin might fit, so only an exact pin can contradict engines.
        if engines and all(release.groups()) and not satisfies(latest, engines):
            findings.append(f"The pin {pin} does not satisfy engines.node {engines!r}.")
    package = read_json_file(str(root / "package.json"))
    if not isinstance(package, dict):
        raise ValueError("package.json must be an object")
    selected, omitted = node_checks(package)
    tools = ("typescript", "oxlint", "oxfmt", "vitest", "jest", "mocha", "@playwright/test")
    dependencies = set()
    for key in ("devDependencies", "dependencies"):
        if isinstance(package.get(key), dict):
            dependencies.update(package[key])
    return {"pin": pin, "engines": engines, "declared_tools": [tool for tool in tools if tool in dependencies],
            "suggested_checks": selected, "skipped_write_or_watch": omitted,
            "path": os.path.relpath(source, root) if source else ".node-version",
            "findings": findings,
            "next_argv": ["basaltw", "node", "status", "--project", str(root), "--json"]}


def _starting_point(root: Path, name: str) -> dict:
    """What a checkout without this file offers to someone adding it."""
    if name == "cleanup":
        return {"unlisted_output": _output_directories(root, []),
                "next_argv": ["basaltw", "agent", "storage", "project", str(root), "--json"]}
    if name != "build":
        return {}
    from lib.manifest_init import propose_manifest

    try:
        kind = propose_manifest(str(root))["kind"]
    except (OSError, ValueError) as exc:
        return {"detected_kind": None, "note": str(exc)}
    return {"detected_kind": kind, "next_argv": ["basaltw", "manifest", "init", str(root), "--dry-run", "--json"]}


def _native_ci(root: Path) -> list[str]:
    found = [path for directory in (".github", ".forgejo", ".gitea")
             for path in sorted((root / directory / "workflows").glob("*.y*ml"))]
    found += [path for path in (root / ".gitlab-ci.yml",) if path.is_file()]
    return [path.relative_to(root).as_posix() for path in found[:_MAX_LISTED]]


def survey_project(repository: str = ".") -> dict:
    try:
        root = Path(_repository_root(repository))
    except RuntimeError as exc:
        raise ValueError(f"The survey needs a Git checkout that this account can read. {exc}") from exc
    paths = [path for path, _ in FILES.values()]
    tracked = _tracked(root, paths)
    ignored = _ignored(root, [*paths, PRIVATE_STATE])
    readers = {"instructions": _instructions, "build": _build, "recipes": _recipes, "t3": _t3,
               "publishing": _publishing, "cleanup": _cleanup}
    items = []
    for name, (path, reason) in FILES.items():
        item: dict = {"name": name, "path": path}
        try:
            details = readers[name](root)
        except (OSError, RuntimeError, ValueError) as exc:
            details = {"findings": [str(exc)]}
            item["status"] = "invalid"
        if details is None and path in tracked:
            items.append({**item, "status": "not checked out", "git": "tracked", "findings": [
                f"Git tracks {path} and this checkout leaves it out. Survey a full checkout before changing it."]})
            continue
        if details is None:
            items.append({**item, "status": "absent", "add_when": reason, **_starting_point(root, name)})
            continue
        item.setdefault("status", "configured")
        if os.path.lexists(root / path):
            item["git"] = "tracked" if path in tracked else "ignored" if path in ignored else "untracked"
        if item.get("git") == "ignored":
            details["findings"].append(f"Git ignores {path}. " + (_IGNORE_STATE if "/" in path else f"Add !/{path}."))
        if name == "publishing" and PRIVATE_STATE not in ignored:
            details["findings"].append(f"Git would add {PRIVATE_STATE}, a private record. {_IGNORE_STATE}")
        items.append({**item, **details})
    try:
        node = _node(root)
    except (OSError, ValueError) as exc:
        node = {"path": ".node-version", "status": "invalid", "findings": [str(exc)]}
    if node:
        items.append({"name": "node", "status": "configured" if node.get("pin") else "absent", **node})
    return {"repository": str(root), "native_ci": _native_ci(root), "items": items,
            "finding_count": sum(len(item.get("findings", [])) for item in items), "guide": GUIDE}


def _print_survey(result: dict) -> None:
    count = result["finding_count"]
    print(f"{result['repository']} · {count} finding{'' if count == 1 else 's'}")
    if result["native_ci"]:
        print("Existing CI: " + ", ".join(result["native_ci"]))
    for item in result["items"]:
        state = item["status"] + (f", {item['git']}" if "git" in item else "")
        print(f"\n{item['name']} · {item['path']} · {state}")
        for key, value in item.items():
            if key in ("name", "path", "status", "git", "findings", "next_argv", "add_when") or value in (None, [], {}):
                continue
            if isinstance(value, dict):
                value = [f"{name} × {count}" for name, count in value.items()]
            text = ", ".join(value) if isinstance(value, list) else str(value)
            print(f"  {key.replace('_', ' ')}: {text}")
        if "add_when" in item:
            print("  add when: " + item["add_when"])
        for finding in item.get("findings", []):
            print("  ! " + finding)
        if "next_argv" in item:
            print("  next: " + shlex.join(item["next_argv"]))


def run_survey_command(args: argparse.Namespace) -> int:
    try:
        result = success(**survey_project(args.repository))
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        result = failure(exception_issue(exc), str(exc))
    if args.json:
        return write_result(result)
    if result["ok"]:
        _print_survey(result)
    else:
        print(f"Error: {result['error']}")
    return exit_status(result)
