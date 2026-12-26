"""Fingerprint the repository code a long-running service holds in memory.

A service keeps the modules it loaded at start. Setup writes this value into the
unit, so a change to any of those modules restarts the service and other changes
leave it running. Modules a service imports later, inside a function, are not
covered; list one as another entry when its age matters.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable, Iterator
import hashlib
from pathlib import Path

from lib.validation import validate_filesystem_path


def _load_time_imports(nodes: Iterable[ast.AST]) -> Iterator[ast.Import | ast.ImportFrom]:
    for node in nodes:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            yield node
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        elif isinstance(node, ast.If) and ast.unparse(node.test).endswith("TYPE_CHECKING"):
            yield from _load_time_imports(node.orelse)
        else:
            yield from _load_time_imports(ast.iter_child_nodes(node))


def _module_files(root: Path, name: str) -> Iterator[Path]:
    """Yield a module and the packages Python initializes before it."""
    parts = name.split(".")
    for end in range(1, len(parts) + 1):
        base = root.joinpath(*parts[:end])
        for path in (base / "__init__.py", base.with_suffix(".py")):
            if path.is_file():
                yield path
                break


def loaded_sources(root: Path, entries: Iterable[Path]) -> list[Path]:
    """Find the files under ``root`` that starting ``entries`` would load."""
    validate_filesystem_path(str(root), must_exist=True)
    pending = list(entries)
    found: set[Path] = set()
    while pending:
        path = pending.pop()
        if path in found:
            continue
        found.add(path)
        for node in _load_time_imports(ast.parse(path.read_bytes(), filename=str(path)).body):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            else:
                package = path.parent.relative_to(root).parts if node.level else ()
                base = ".".join((*package[:len(package) - max(node.level - 1, 0)],
                                 *([node.module] if node.module else ())))
                # An imported name can be a submodule instead of an attribute.
                names = [base, *(f"{base}.{alias.name}" for alias in node.names)]
            for name in names:
                pending.extend(_module_files(root, name))
    return sorted(found)


def source_revision(root: Path, entries: Iterable[Path]) -> str:
    """Hash the code that starting ``entries`` would load from ``root``."""
    digest = hashlib.sha256()
    for path in loaded_sources(root, entries):
        digest.update(str(path).encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()
