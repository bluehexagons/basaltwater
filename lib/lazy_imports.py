"""Import a module's rarely needed names on first use.

Commands start in milliseconds because most of what they can do is not loaded.
A module lists such names once, and tests can patch them like ordinary imports::

    __getattr__, _lazy = lazy_names(globals(), {
        "secrets": ("secrets", None),
        "run": ("lib.remote_utils", "run"),
    })
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from importlib import import_module
from typing import Any


def lazy_names(
    namespace: dict[str, Any], sources: Mapping[str, tuple[str, str | None]],
) -> tuple[Callable[[str], Any], Callable[[str], Any]]:
    """Return a module ``__getattr__`` and a function that reads a name inside the module.

    ``sources`` maps each name to its module and attribute, or to None for the
    module itself. Python calls ``__getattr__`` only from outside a module, so
    code inside it reads ``_lazy("run")``. Both keep a value a test has patched.
    """

    def load(name: str) -> Any:
        source = sources.get(name)
        if source is None:
            raise AttributeError(f"module {namespace['__name__']!r} has no attribute {name!r}")
        module_name, attribute = source
        module = import_module(module_name)
        value = namespace[name] = module if attribute is None else getattr(module, attribute)
        return value

    def read(name: str) -> Any:
        value = namespace.get(name)
        return load(name) if value is None else value

    return load, read
