"""Imports inside program text resolve, including text that runs on another host."""

from __future__ import annotations

from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parent.parent
IMPORT = re.compile(r"""^[ \t'"]*from ((?:lib|common)(?:\.\w+)*) import ([^\n(#;\\'"]*)""", re.MULTILINE)


def _unresolved(module: str, names: str) -> list[str]:
    base = ROOT.joinpath(*module.split("."))
    source = next((path for path in (base.with_suffix(".py"), base / "__init__.py") if path.is_file()), None)
    if source is None and not base.is_dir():
        return [module]
    text = source.read_text(encoding="utf-8") if source else ""
    return [f"{module}.{name}" for name in (part.split(" as ")[0].strip() for part in names.split(","))
            if name and not re.search(rf"\b{re.escape(name)}\b", text)
            and not (base / f"{name}.py").is_file() and not (base / name).is_dir()]


class ProgramImportTests(unittest.TestCase):
    def test_imports_in_source_text_name_existing_modules(self):
        # Importing a module never runs the programs it holds as text, so a
        # moved module would otherwise fail only on the host that runs them.
        found = 0
        stale = []
        for directory in ("lib", "common"):
            for path in sorted((ROOT / directory).rglob("*.py")):
                for match in IMPORT.finditer(path.read_text(encoding="utf-8")):
                    found += 1
                    stale.extend(f"{path.relative_to(ROOT)}: {name}" for name in _unresolved(match[1], match[2]))
        self.assertGreater(found, 1000)
        self.assertEqual(stale, [])

    def test_a_moved_module_or_name_is_reported(self):
        self.assertEqual(_unresolved("lib.no_such_module", "value"), ["lib.no_such_module"])
        self.assertEqual(_unresolved("lib", "no_such_module as module"), ["lib.no_such_module"])
        self.assertEqual(_unresolved("lib.validation", "validate_network_ip, no_such_check"), ["lib.validation.no_such_check"])


if __name__ == "__main__":
    unittest.main()
