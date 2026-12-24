"""Imports inside program text resolve, including text that runs on another host."""

from __future__ import annotations

from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parent.parent
PACKAGES = (
    "common", "deploy", "desktop", "game", "lib", "plugins",
    "scripts", "security", "smb", "sync", "web", "windows",
)
SCRIPTS = ("basaltwater.py", "remote_setup.py", "run_tests.py", "setup.py")
_PKG_ALT = "|".join(re.escape(name) for name in PACKAGES)
IMPORT = re.compile(rf"""^[ \t'"]*from ((?:{_PKG_ALT})(?:\.\w+)*) import ([^\n(#;\\'"]*)""", re.MULTILINE)
PLAIN_IMPORT = re.compile(rf"""^[ \t'"]*import ((?:{_PKG_ALT})(?:\.\w+)*)\b""", re.MULTILINE)
MODULE_RUN = re.compile(rf"""(?<![\w.-])-m['"\s,]+((?:{_PKG_ALT})(?:\.\w+)*)\b""")


def _unresolved(module: str, names: str) -> list[str]:
    base = ROOT.joinpath(*module.split("."))
    source = next((path for path in (base.with_suffix(".py"), base / "__init__.py") if path.is_file()), None)
    if source is None and not base.is_dir():
        return [module]
    text = source.read_text(encoding="utf-8") if source else ""
    return [f"{module}.{name}" for name in (part.split(" as ")[0].strip() for part in names.split(","))
            if name and not re.search(rf"\b{re.escape(name)}\b", text)
            and not (base / f"{name}.py").is_file() and not (base / name).is_dir()]


def _unresolved_module(module: str, *, runnable: bool = False) -> list[str]:
    base = ROOT.joinpath(*module.split("."))
    if base.with_suffix(".py").is_file():
        return []
    if runnable:
        return [] if (base / "__main__.py").is_file() else [f"-m {module}"]
    return [] if (base / "__init__.py").is_file() or base.is_dir() else [f"import {module}"]


def _source_files() -> list[Path]:
    files = [path for directory in PACKAGES for path in sorted((ROOT / directory).rglob("*.py"))
             if "node_modules" not in path.parts and not path.is_symlink()]
    files.extend(ROOT / name for name in SCRIPTS if (ROOT / name).is_file())
    return files


class ProgramImportTests(unittest.TestCase):
    def test_imports_in_source_text_name_existing_modules(self):
        # Importing a module never runs the programs it holds as text, so a
        # moved module would otherwise fail only on the host that runs them.
        found_imports = 0
        found_modules = 0
        stale = []
        for path in _source_files():
            text = path.read_text(encoding="utf-8")
            rel = path.relative_to(ROOT)
            for match in IMPORT.finditer(text):
                found_imports += 1
                stale.extend(f"{rel}: {name}" for name in _unresolved(match[1], match[2]))
            for match in PLAIN_IMPORT.finditer(text):
                found_imports += 1
                stale.extend(f"{rel}: {name}" for name in _unresolved_module(match[1]))
            for match in MODULE_RUN.finditer(text):
                found_modules += 1
                stale.extend(f"{rel}: {name}" for name in _unresolved_module(match[1], runnable=True))
        self.assertGreater(found_imports, 4000)
        self.assertGreaterEqual(found_modules, 15)
        self.assertEqual(stale, [])

    def test_a_moved_module_or_name_is_reported(self):
        self.assertEqual(_unresolved("lib.no_such_module", "value"), ["lib.no_such_module"])
        self.assertEqual(_unresolved("lib", "no_such_module as module"), ["lib.no_such_module"])
        self.assertEqual(_unresolved("lib.validation", "validate_network_ip, no_such_check"), ["lib.validation.no_such_check"])
        self.assertEqual(_unresolved_module("lib.no_such_module"), ["import lib.no_such_module"])
        self.assertEqual(_unresolved_module("lib.no_such_module", runnable=True), ["-m lib.no_such_module"])
        self.assertEqual(_unresolved_module("lib.builds", runnable=True), ["-m lib.builds"])


if __name__ == "__main__":
    unittest.main()
