"""Check declared Python minimums and a pip resolution against PyPI releases."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import tomllib
from urllib.request import urlopen

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

# Reviewed advisories that have no fixed release and do not affect Basaltwater.
# Each entry covers one exact release and stops applying once PyPI lists a fix.
ACCEPTED_ADVISORIES: dict[tuple[str, str, str], str] = {
    ("pillow", "13.0.0", "GHSA-rr9w-vmjp-9cg9"): "only ImageMath is affected and Basaltwater never uses it",
}


def releases(metadata: dict, report: dict) -> set[tuple[str, Version]]:
    project = metadata["project"]
    requirements = [*metadata["build-system"]["requires"], *project["dependencies"]]
    for group in project["optional-dependencies"].values():
        requirements.extend(group)
    result = set()
    for raw in requirements:
        requirement = Requirement(raw)
        floors = [Version(spec.version) for spec in requirement.specifier if spec.operator in {">=", "=="}]
        if not floors or max(floors) not in requirement.specifier:
            raise ValueError(f"Missing usable minimum for {requirement.name}")
        result.add((canonicalize_name(requirement.name), max(floors)))
    if report["version"] != "1" or not report["install"]:
        raise ValueError("Expected a nonempty pip install report")
    for item in report["install"]:
        package = item["metadata"]
        name = canonicalize_name(package["name"], validate=True)
        if name != canonicalize_name(project["name"]):
            result.add((name, Version(package["version"])))
    return result


def advisories(name: str, version: Version) -> tuple[list[str], list[str]]:
    """Return the active advisory IDs that block a release and those accepted for it."""
    with urlopen(f"https://pypi.org/pypi/{name}/{version}/json", timeout=15) as response:
        record = json.load(response)
    info = record["info"]
    if canonicalize_name(info["name"]) != name or Version(info["version"]) != version:
        raise ValueError("Unexpected PyPI release")
    entries = record["vulnerabilities"]
    if not isinstance(entries, list):
        raise ValueError("Invalid PyPI advisory response")
    blocking, accepted = set(), set()
    for entry in entries:
        if entry.get("withdrawn"):
            continue
        reviewed = (name, str(version), entry["id"]) in ACCEPTED_ADVISORIES
        # Require an explicit empty list so a changed response cannot extend an exception.
        (accepted if reviewed and entry.get("fixed_in") == [] else blocking).add(entry["id"])
    return sorted(blocking), sorted(accepted - blocking)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    project = Path(__file__).resolve().parents[1] / "pyproject.toml"
    packages = releases(tomllib.loads(project.read_text("utf-8")), json.loads(args.report.read_bytes()))
    failed = False
    for name, version in sorted(packages):
        try:
            issues, accepted = advisories(name, version)
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f"Could not check {name}=={version} ({type(error).__name__})", file=sys.stderr)
            failed = True
            continue
        for advisory in accepted:
            reason = ACCEPTED_ADVISORIES[name, str(version), advisory]
            print(f"{name}=={version} has accepted advisory {advisory}: {reason}")
        if issues:
            print(f"{name}=={version} has active advisories {', '.join(issues)}", file=sys.stderr)
            failed = True
    print(f"PyPI advisory check {'failed' if failed else 'passed'} for {len(packages)} releases")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
