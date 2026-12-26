"""Service revisions cover exactly the code a service loads at start."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from lib.source_revision import loaded_sources, source_revision


ROOT = Path(__file__).resolve().parents[1]
_LOADED = """
import importlib, json, sys
root = sys.argv[1]
sys.path.insert(0, root)
importlib.import_module(sys.argv[2])
files = {getattr(module, "__file__", None) for module in list(sys.modules.values())}
print(json.dumps(sorted(name for name in files if name and name.startswith(root + "/"))))
"""


class SourceRevisionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name, content in {
            "service.py": (
                "import json\nfrom typing import TYPE_CHECKING\nimport pkg.direct\n"
                "from pkg import member, VALUE\n"
                "if TYPE_CHECKING:\n    import pkg.typing_only\n"
                "try:\n    from pkg.guarded import thing\nexcept ImportError:\n    pass\n"
                "def later():\n    import pkg.deferred\n"
            ),
            "pkg/__init__.py": "VALUE = 1\n",
            "pkg/direct.py": "from .nested import leaf\nfrom . import sibling\n",
            "pkg/member.py": "import service\n",
            "pkg/sibling.py": "",
            "pkg/guarded.py": "class Loaded:\n    from pkg import in_class\n",
            "pkg/in_class.py": "",
            "pkg/nested/__init__.py": "",
            "pkg/nested/leaf.py": "from ..parent import value\n",
            "pkg/parent.py": "value = 1\n",
            "pkg/typing_only.py": "",
            "pkg/deferred.py": "",
            "pkg/unrelated.py": "",
        }.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        self.entry = self.root / "service.py"

    def test_follows_only_imports_that_run_at_load_time(self) -> None:
        found = {str(path.relative_to(self.root)) for path in loaded_sources(self.root, [self.entry])}
        self.assertEqual(found, {
            "service.py", "pkg/__init__.py", "pkg/direct.py", "pkg/member.py", "pkg/sibling.py",
            "pkg/guarded.py", "pkg/in_class.py", "pkg/nested/__init__.py", "pkg/nested/leaf.py", "pkg/parent.py",
        })

    def test_changes_with_loaded_code_only(self) -> None:
        revision = source_revision(self.root, [self.entry])
        for name in ("pkg/unrelated.py", "pkg/deferred.py", "pkg/typing_only.py"):
            (self.root / name).write_text("CHANGED = True\n", encoding="utf-8")
        self.assertEqual(source_revision(self.root, [self.entry]), revision)
        (self.root / "pkg/nested/leaf.py").write_text("value = 2\n", encoding="utf-8")
        self.assertNotEqual(source_revision(self.root, [self.entry]), revision)

    def test_matches_what_python_loads_for_each_service(self) -> None:
        for module in ("common.service_tools.basaltwater_web_control", "lib.agent.task_worker"):
            with self.subTest(module=module):
                loaded = json.loads(subprocess.run(
                    # Exclude site startup hooks from virtual environments inside the checkout.
                    [sys.executable, "-I", "-S", "-c", _LOADED, str(ROOT), module],
                    check=True, capture_output=True, text=True, timeout=60,
                ).stdout)
                entry = ROOT / (module.replace(".", "/") + ".py")
                self.assertEqual([str(path) for path in loaded_sources(ROOT, [entry])], loaded)


if __name__ == "__main__":
    unittest.main()
