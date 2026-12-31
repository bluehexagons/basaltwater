"""Local rehearsal of explicit CI steps and read-only project checks."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shlex
import shutil
import sys
import time

from lib.builds.manifest import CI_STAGES, manifest_components, required_tools
from lib.builds.protocol import parse_build_components
from lib.project_manifest import Manifest, load_manifest, resolve_public_udp
from lib.setup_directories import check_directory_path, directory_fd
from lib.streamed_process import run_streamed
from lib.tool_results import exception_issue, exit_status, failure, success, write_result
from lib.validation import validate_filesystem_path


def _steps(root: Path, manifest: Manifest, stage: str | None):
    for name in CI_STAGES:
        if stage and name != stage:
            continue
        for index, step in enumerate(manifest.ci.get(name, []), 1):
            # Managed CI prefixes argv with env. Avoid treating a program as an
            # env option or assignment there and a literal executable locally.
            if step.argv[0].startswith("-") or "=" in step.argv[0]:
                raise ValueError(f"ci.{name} step {index} needs an executable as argv[0]. Put assignments in env.")
            check_directory_path(str(root / step.directory))
            yield name, index, step


def _output(chunk: str) -> None:
    print(chunk, end="", file=sys.stderr, flush=True)


def _ci(root: Path, manifest: Manifest | None, args: argparse.Namespace) -> dict:
    if not 1 <= args.timeout <= 14400:
        raise ValueError("Use a total timeout of 1 to 14400 seconds.")
    if not manifest or not manifest.ci:
        raise ValueError("Add explicit ci steps to basaltwater.json before running local CI.")
    steps = list(_steps(root, manifest, args.stage))
    if not steps:
        raise ValueError(f"No ci.{args.stage} steps in basaltwater.json.")
    if args.dry_run:
        return success(status="preview", effect="none", steps=[
            {"stage": name, "step": index, "directory": step.directory,
             "argv": step.argv, "env_names": sorted(step.env)}
            for name, index, step in steps])

    results = []
    deadline = time.monotonic() + args.timeout
    for completed, (name, index, step) in enumerate(steps):
        label = f"ci.{name} step {index}"
        context = {"stage": name, "step": index, "completed_steps": completed, "effect": "unknown",
                   "step_results": results}
        record = {"stage": name, "step": index}
        results.append(record)
        started = time.perf_counter_ns()
        try:
            # A previous step might have created or replaced the directory.
            cwd = str(root / step.directory)
            with directory_fd(cwd):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                _output(f"[{label}] {step.directory} · {step.argv[0]}\n")
                code = run_streamed(step.argv, timeout=remaining, cwd=cwd, env={**os.environ, **step.env},
                                    on_output=_output, cleanup_group_on_exit=True)
        except TimeoutError:
            record["status"] = "timeout"
            return failure("wait_timeout", f"{label} exceeded the total {args.timeout}s timeout.", **context)
        except (OSError, ValueError) as exc:
            record["status"] = "error"
            return failure(exception_issue(exc), f"{label}: {exc}", **context)
        finally:
            record["elapsed_ms"] = (time.perf_counter_ns() - started) // 1_000_000
        record.update(status="failed" if code else "passed", exit_code=code)
        if code:
            return failure("command_failed", f"{label} exited with status {code}.", exit_code=code, **context)
    return success(status="passed", completed_steps=len(steps), step_results=results)


def _interval(seconds: int | None) -> str:
    if seconds is None:
        return "on request"
    size, unit = next((size, unit) for size, unit in ((86400, "d"), (3600, "h"), (60, "m")) if seconds % size == 0)
    return f"every {seconds // size}{unit}"


def _live_checks(root: Path, manifest: Manifest | None, args: argparse.Namespace) -> dict:
    from lib.live_checks import run_check

    checks = manifest.live_checks if manifest else {}
    if not checks:
        raise ValueError("Add live_checks to basaltwater.json before running them.")
    unknown = sorted(set(args.check) - set(checks))
    if unknown:
        raise ValueError(f"No live check named {', '.join(unknown)}. Choose from {', '.join(checks)}.")
    selected = {name: check for name, check in checks.items() if not args.check or name in args.check}
    if args.dry_run:
        return success(status="preview", effect="none", live_checks=[
            {"check": name, "status": _interval(check.every), "timeout": check.timeout, "argv": check.step.argv,
             "directory": check.step.directory, "env_names": sorted(check.step.env)}
            for name, check in selected.items()])
    results = []
    for name, check in selected.items():
        _output(f"[{name}] {shlex.join(check.step.argv)}\n")
        started = time.perf_counter_ns()
        status, message = run_check(root, check, dict(os.environ), _output)
        results.append({"check": name, "status": status, "message": message,
                        "elapsed_ms": (time.perf_counter_ns() - started) // 1_000_000})
    failed = [item["check"] for item in results if item["status"] != "passed"]
    if failed:
        return failure("command_failed", f"Live checks failed: {', '.join(failed)}.", effect="unknown", live_checks=results)
    return success(status="passed", live_checks=results)


def _scheduled_live_checks() -> dict:
    from lib.live_checks import scheduled_results, skipped_repositories

    results = scheduled_results()
    guidance = [f"{url} also declares live checks but does not belong to this machine's GitHub login. "
                "Select it with --live-checks GIT_URL to run them." for url in skipped_repositories()]
    if not results:
        guidance.append("No scheduled results on this machine. Use setup or patch --live-checks to run the checks "
                        "of your projects here.")
    failed = sum(item["status"] == "failed" for item in results)
    if failed:
        return failure("command_failed", f"{failed} scheduled live check(s) failing.", effect="none", live_checks=results,
                       guidance=guidance)
    return success(status="scheduled", effect="none", live_checks=results, guidance=guidance)


def review_build(root: Path, manifest: Manifest) -> tuple[dict, list[str]]:
    """Describe declared CI and components with the problems found in them, without running code."""
    problems = []
    stages = {}
    programs = set()
    components = []
    runtimes = None
    for name, _, step in _steps(root, manifest, None):
        stages[name] = stages.get(name, 0) + 1
        if "/" not in step.argv[0] and "PATH" not in step.env:
            programs.add(step.argv[0])
        if not (root / step.directory).is_dir():
            problems.append(f"ci.{name} needs {step.directory}. Ensure an earlier step creates it.")
    if stages:
        parse_build_components(manifest_components(manifest, workflow=True))
        if "test" not in stages:
            problems.append("No ci.test steps. Check that your build includes the intended tests.")
    for component in manifest.components:
        row = {"name": component.name, "type": component.type, "hooks": len(component.build)}
        if component.type == "static":
            selector = [str(root), "--component", component.name]
            row.update(output=component.output, mount=component.path, spa=component.spa,
                       check_output_argv=["basaltw", "manifest", "check-output", *selector, "--require-complete", "--json"],
                       rehearse_argv=["basaltw", "manifest", "rehearse", *selector, "--json"])
        if component.public_udp:
            row["public_udp"] = [listener.port for listener in component.public_udp]
        components.append(row)
    try:
        resolve_public_udp(manifest, False)
    except ValueError as exc:
        problems.append(f"Only one deployment of this project can run per host. {exc}.")
    if manifest.components or stages:
        try:
            runtimes = required_tools(manifest, source_path=str(root))
            exports = parse_build_components(manifest_components(manifest)) if manifest.components else []
        except ValueError as exc:
            problems.append(f"Review remote build requirements and prebuilt artifact selection. {exc}")
        else:
            for item, export in zip(components, exports):
                item["artifacts"] = export["artifacts"]
                if "." in export["artifacts"]:
                    problems.append(f"{item['name']} exports the repository root. Review every file for public access.")
    return {"ci_stages": stages, "ci_programs": sorted(programs), "components": components,
            "build_runtimes": runtimes}, problems


def _check(root: Path, manifest: Manifest | None, args: argparse.Namespace) -> dict:
    from lib.manifest_publishing import check_publishing

    guidance = []
    issues = []
    mappings = check_publishing(root, args.tag, args.assets_dir, guidance, issues,
                                checksums=args.checksums, testing_only=args.testing_only, release=args.release)
    if not manifest and not mappings:
        raise ValueError("No basaltwater.json or .basaltwater/publishing.json found. Try basaltw manifest init --dry-run.")
    build = {"ci_stages": {}, "ci_programs": [], "components": [], "build_runtimes": None}
    if manifest:
        build, problems = review_build(root, manifest)
        guidance.extend(problems)
        missing = [program for program in build["ci_programs"] if shutil.which(program) is None]
        if missing:
            guidance.append("Missing from the current PATH before installation: " + ", ".join(missing))
        if "godot" in build["ci_programs"]:
            guidance.append("Confirm the worker has Godot and matching export templates.")
        guidance.append("Review basaltw manifest ci --dry-run before running local CI in a trusted checkout."
                        if build["ci_stages"] else
                        "No explicit ci steps. Local CI does not execute deployment hooks.")
        if manifest.publishing and not mappings:
            guidance.append("Publishing languages describe communications. Add .basaltwater/publishing.json for GitHub archive mappings.")
    if manifest and manifest.live_checks:
        guidance.append("Live checks run with basaltw manifest live-checks: " + ", ".join(
            f"{name} ({_interval(check.every)})" for name, check in manifest.live_checks.items()))
    details = dict(manifest=manifest is not None, **build,
                   release_assets=mappings, testing_only=args.testing_only, guidance=guidance)
    if issues:
        return failure("invalid_input", "\n".join(issues), stage="check", effect="none", **details)
    return success(status="checked", **details)


def _print_live_checks(rows: list[dict]) -> None:
    for row in rows:
        label = row.get("check") or "all checks"
        if row.get("repository"):
            label = f"{row['repository'].rsplit('/', 1)[-1].removesuffix('.git')} · {label}"
        checked = (time.strftime(" · checked %Y-%m-%d %H:%M", time.localtime(row["checked"]))
                   if row.get("checked") else "")
        message = f" · {row['message']}" if row.get("message") else ""
        command = f" · {shlex.join(row['argv'])}" if "argv" in row else ""
        print(f"{label}: {row['status']}{checked}{message}{command}")
        if row["status"] == "failed" and row.get("log"):
            print(f"  Output: {row['log']}")


def _print_report(result: dict) -> None:
    _print_live_checks(result.get("live_checks", []))
    if "steps" in result:
        for step in result["steps"]:
            names = ", ".join(step["env_names"])
            suffix = f" (env: {names})" if names else ""
            print(f"ci.{step['stage']} [{step['directory']}] {shlex.join(step['argv'])}{suffix}")
    if "completed_steps" in result:
        print(f"CI steps completed: {result['completed_steps']}")
    if result.get("manifest"):
        print("CI:", ", ".join(f"{s} × {n}" for s, n in result["ci_stages"].items()) or "no explicit stages")
        if result["ci_programs"]:
            print("CI programs requiring PATH lookup:", ", ".join(result["ci_programs"]))
        if result["build_runtimes"] is not None:
            print("Build runtimes:", ", ".join(result["build_runtimes"]) or "none selected")
        for item in result["components"]:
            paths = ", ".join(item.get("artifacts", [])) or "review artifact selection"
            listeners = "".join(f" · public UDP {port}" for port in item.get("public_udp", []))
            print(f"{item['name']} ({item['type']}) · {item['hooks']} build hooks · {paths}{listeners}")
            if "check_output_argv" in item:
                print(f"  After building {item['output']} for {item['mount']}")
                print("   ", shlex.join(item["check_output_argv"]))
                print("   ", shlex.join(item["rehearse_argv"]))
    for row in result.get("release_assets", []):
        mode = " (browser)" if row["browser"] else ""
        verified = " · SHA-256 verified" if row.get("checksum_verified") else ""
        print(f"{row['track']} [{row['edition']}] {row['archive']} → {row['destination']}{mode} · {row['status']}{verified}")
    for instruction in result.get("guidance", []):
        print("- " + instruction)
    if not result["ok"]:
        print(result["error"], file=sys.stderr)


def run_workflow_command(args: argparse.Namespace) -> int:
    try:
        if getattr(args, "scheduled", False):
            result = _scheduled_live_checks()
            if args.json:
                return write_result(result)
            _print_report(result)
            return exit_status(result)
        validate_filesystem_path(args.repository, must_exist=True)
        root = Path(args.repository).resolve()
        if not root.is_dir():
            raise ValueError("Manifest repository must be a directory.")
        manifest = load_manifest(str(root))
        command = {"ci": _ci, "live-checks": _live_checks}.get(args.manifest_command, _check)
        result = command(root, manifest, args)
    except (OSError, ValueError) as exc:
        result = failure(exception_issue(exc), str(exc), stage="preflight", effect="none")
    if args.json:
        return write_result(result)
    _print_report(result)
    return exit_status(result)
