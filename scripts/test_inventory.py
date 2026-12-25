#!/usr/bin/env python3
"""Inventory test structure and validate suite ownership without importing tests."""

from __future__ import annotations

import argparse
import ast
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def selection_errors(root: Path, patterns: dict[str, tuple[str, ...]], suites: dict[str, list[str]]) -> list[str]:
    """Check every suite and pattern without parsing or importing test modules."""
    tests_root = root / "tests"
    discovered: set[str] = set()
    by_path: set[str] = set()
    by_dir: dict[str, list[str]] = {}
    if tests_root.is_dir():
        root_str = str(root)
        for dirpath, dirnames, filenames in os.walk(tests_root):
            dirnames[:] = [d for d in dirnames if d != "__pycache__"]
            rel_dir = os.path.relpath(dirpath, root_str).replace(os.sep, "/")
            prefix = rel_dir.replace("/", ".")
            names = by_dir.setdefault(rel_dir, [])
            for name in filenames:
                if name.startswith("test_") and name.endswith(".py"):
                    by_path.add(f"{rel_dir}/{name}")
                    names.append(name)
                    discovered.add(f"{prefix}.{name[:-3]}")
    owned = {selector for name in patterns for selector in suites.get(name, [])}
    errors = [f"Unowned test module: {selector}" for selector in sorted(discovered - owned)]
    for name, selectors in sorted(suites.items()):
        if name != "all" and not selectors:
            errors.append(f"Empty suite: {name}")
        for selector in selectors:
            if selector not in discovered:
                errors.append(f"Stale selector in {name}: {selector}")
    for name, globs in sorted(patterns.items()):
        for pattern in globs:
            if "**" in pattern:
                matched = any(path.is_file() for path in root.glob(pattern))
            elif not any(ch in pattern for ch in "*?["):
                matched = pattern in by_path or (root / pattern).is_file()
            else:
                parent, _, leaf = pattern.rpartition("/")
                if pattern.startswith("tests/") and not any(ch in parent for ch in "*?["):
                    matched = any(fnmatchcase(fname, leaf) for fname in by_dir.get(parent, ()))
                else:
                    matched = any(path.is_file() for path in root.glob(pattern))
            if not matched:
                errors.append(f"Empty pattern in {name}: {pattern}")
    return errors


def duplicate_definition_errors(tree: ast.Module, selector: str) -> list[str]:
    """Find definitions that Python would replace before test discovery."""
    errors = []

    def check(body: list[ast.stmt], scope: str) -> None:
        seen: dict[str, int] = {}
        for node in body:
            if isinstance(node, ast.ClassDef):
                check(node.body, f"{scope}.{node.name}")
            elif not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or not node.name.startswith("test"):
                continue
            if node.name in seen:
                errors.append(
                    f"Duplicate test definition: {scope}.{node.name} "
                    f"on lines {seen[node.name]} and {node.lineno}"
                )
            seen[node.name] = node.lineno

    check(tree.body, selector)
    return errors


def inventory(
    root: Path, patterns: dict[str, tuple[str, ...]], suites: dict[str, list[str]],
) -> dict:
    """Report static definitions, candidate cost sites, and broken selections.

    Cost sites are review candidates, not proof of real I/O or redundant tests.
    Definitions include helper functions and do not equal unittest's run count.
    """
    modules = []
    errors = selection_errors(root, patterns, suites)
    for path in sorted((root / "tests").rglob("test_*.py")):
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        selector = ".".join(path.relative_to(root).with_suffix("").parts)
        errors.extend(duplicate_definition_errors(tree, selector))
        owners = sorted(name for name in patterns if selector in suites.get(name, []))
        sites = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if isinstance(node.func, ast.Attribute) and node.func.attr in {"sleep", "Popen", "run", "serve_forever"}:
                function = ast.unparse(node.func)
                sites.append({"line": node.lineno, "call": function})
        modules.append({
            "module": selector,
            "lines": len(source.splitlines()),
            "definitions": sum(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                               and node.name.startswith("test") for node in ast.walk(tree)),
            "domains": owners,
            "cost_candidates": sorted(sites, key=lambda site: site["line"]),
        })
    return {
        "modules": len(modules),
        "definitions": sum(module["definitions"] for module in modules),
        "lines": sum(module["lines"] for module in modules),
        "suite_modules": {name: len(selectors) for name, selectors in sorted(suites.items()) if name != "all"},
        "cross_domain": [module["module"] for module in modules if len(module["domains"]) > 1],
        "errors": errors,
        "inventory": modules,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="Include per-module structure and candidate cost sites")
    output.add_argument("--suites", action="store_true", help="Only check suite ownership, without parsing tests")
    args = parser.parse_args(argv)
    from run_tests import TEST_SUITE_PATTERNS, TEST_SUITES

    if args.suites:
        errors = selection_errors(ROOT, TEST_SUITE_PATTERNS, TEST_SUITES)
        for error in errors:
            print(error, file=sys.stderr)
        print("Update TEST_SUITE_PATTERNS in run_tests.py" if errors else "Test suite check passed",
              file=sys.stderr if errors else sys.stdout)
        return int(bool(errors))
    report = inventory(ROOT, TEST_SUITE_PATTERNS, TEST_SUITES)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"Test inventory: {report['modules']} modules, {report['definitions']} definitions, {report['lines']} lines")
        print(f"Cross-domain modules: {len(report['cross_domain'])} (legitimate overlap is retained)")
        for error in report["errors"]:
            print(error, file=sys.stderr)
        if not report["errors"]:
            print("Suite ownership, selectors and patterns are current")
    return int(bool(report["errors"]))


if __name__ == "__main__":
    raise SystemExit(main())
