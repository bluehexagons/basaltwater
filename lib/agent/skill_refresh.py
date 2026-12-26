"""Update an account's installed skill bundles from the invoked Basaltwater source."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import pwd

from lib.agent import skill_catalog as catalog
from lib.agent.skill_bundles import _INVENTORY, install_skill_bundle, legacy_antigravity_manifest
from lib.tool_results import add_json_option, exception_issue, exit_status, failure, from_report, write_result
from lib.types import JSONDict


def add_skills_parser(commands: argparse._SubParsersAction) -> None:
    root = commands.add_parser("skills", help="Update this account's installed Basaltwater skills")
    actions = root.add_subparsers(dest="skills_action", required=True)
    refresh = actions.add_parser(
        "refresh", help="Copy current skills from this Basaltwater source without running setup",
        description="Update the skills that setup installed for this account. Setup still chooses which "
                    "skills to add or remove. Personal skills and edited supporting files stay unchanged. "
                    "An edited SKILL.md that keeps the managed marker is replaced.",
    )
    refresh.add_argument("names", nargs="*", metavar="NAME", help="Skill to update; default: every installed skill")
    refresh.add_argument("--dry-run", action="store_true", help="Show what would change without writing files")
    add_json_option(refresh)


def _selected_names(names: list[str]) -> set[str] | None:
    """Accept full IDs and the short names that skill search accepts."""
    if not names:
        return None
    known = set(catalog._source_skills())
    selected = {name if name in known else f"basaltwater-{name}" for name in names}
    if unknown := sorted(selected - known):
        raise ValueError(f"Unknown skill: {', '.join(unknown)}")
    return selected


def _source() -> JSONDict:
    from lib.installation_info import inspect_installation_provenance

    root = catalog.SOURCE_ROOT.parents[1]
    report = inspect_installation_provenance(str(root))
    revision = report["running_source"] or report["setup_snapshot"] or {}
    return {"path": str(root), "commit": revision.get("commit"), "dirty": revision.get("dirty")}


def _refresh_bundle(name: str, destination: Path, status: str, *, dry_run: bool) -> tuple[str, str | None]:
    """Return the outcome and, for anything left alone, the reason."""
    if status == "current":
        return "current", None
    if status == "personal":
        return "skipped", "This is a personal skill"
    if status == "unsafe":
        return "blocked", "Check the path, ownership and permissions"
    # Only a managed marker or a delivery record shows that setup owns the directory.
    if not any(os.path.lexists(destination / entry) for entry in ("SKILL.md", _INVENTORY)):
        return "blocked", "Setup has no record of this directory"
    if dry_run:
        return "outdated", None
    account = pwd.getpwuid(os.geteuid())
    try:
        install_skill_bundle(catalog.SOURCE_ROOT / name, destination, account.pw_uid, account.pw_gid)
    except (OSError, ValueError, RuntimeError) as exc:
        return "blocked", str(exc)
    return "updated", None


def refresh_skills(home: str, names: list[str], *, dry_run: bool = False) -> JSONDict:
    """Update installed bundles independently, so one collision does not stop the rest."""
    if Path(home).stat().st_uid != os.geteuid():
        raise PermissionError("Run this command as the account that owns the skills, without sudo")
    selected = _selected_names(names)
    source = _source()
    skills = []
    for entry in catalog.inspect_skill_catalogs(home, names=selected)["catalogs"]:
        for skill in entry["skills"]:
            destination = Path(entry["path"]) / skill["name"]
            outcome, reason = _refresh_bundle(skill["name"], destination, skill["status"], dry_run=dry_run)
            skills.append({"name": skill["name"], "path": str(destination), "providers": entry["providers"],
                           "outcome": outcome, **({"reason": reason} if reason else {})})
    manifest = legacy_antigravity_manifest(Path(home), os.geteuid())
    if manifest and not dry_run:
        manifest.unlink()
    report = {"source": source, "dry_run": dry_run, "skills": skills,
              "retired_manifest": str(manifest) if manifest else None}
    if not skills:
        return failure("not_installed", "No matching skills are installed for this account. "
                       "Run setup with a coding agent to install them.", **report)
    blocked = sum(skill["outcome"] == "blocked" for skill in skills)
    return from_report(report, ok=not blocked, issue="skills_blocked",
                       error=f"{blocked} skill {'copy was' if blocked == 1 else 'copies were'} left unchanged")


def _print_report(report: JSONDict) -> None:
    source = report["source"]
    revision = f" at {source['commit'][:8]}" if source["commit"] else ""
    print(f"Source: {source['path']}{revision}{' with uncommitted changes' if source['dirty'] else ''}")
    labels = {"updated": "✓ Updated", "outdated": "Would update", "skipped": "- Skipped", "blocked": "✗ Unchanged"}
    for skill in report["skills"]:
        if label := labels.get(skill["outcome"]):
            print(f"  {label} {skill['path']}{': ' + skill['reason'] if 'reason' in skill else ''}")
    if report["retired_manifest"]:
        action = "Would remove" if report["dry_run"] else "✓ Removed"
        print(f"  {action} the old generated Antigravity skill list {report['retired_manifest']}")
    current = sum(skill["outcome"] == "current" for skill in report["skills"])
    if current:
        print(f"  ✓ {current} already current")
    if any(skill["outcome"] == "updated" for skill in report["skills"]) or (
            report["retired_manifest"] and not report["dry_run"]):
        print("Restart open agent sessions to load the updated skills.")
    if not report["ok"]:
        print(report["error"])


def run_skills_command(args: argparse.Namespace) -> int:
    try:
        report = refresh_skills(str(Path.home()), args.names, dry_run=args.dry_run)
    except (OSError, ValueError, RuntimeError) as exc:
        report = failure(exception_issue(exc), str(exc))
    if args.json:
        return write_result(report)
    if "source" in report:
        _print_report(report)
    else:
        print(f"Error: {report['error']}")
    return exit_status(report)
