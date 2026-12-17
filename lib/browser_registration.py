"""Per-user managed browser MCP registrations, separate from runtime health."""

from __future__ import annotations

from importlib import import_module
import os
import stat
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import shutil
    from common.browser_automation_steps import (
        PLAYWRIGHT_MCP_SERVER_NAME,
        PLAYWRIGHT_MCP_WRAPPER,
    )
    from lib.remote_utils import run

_LAZY_IMPORTS: dict[str, tuple[str, str | None]] = {
    "run": ("lib.remote_utils", "run"),
    "shutil": ("shutil", None),
    "PLAYWRIGHT_MCP_SERVER_NAME": ("common.browser_automation_steps", "PLAYWRIGHT_MCP_SERVER_NAME"),
    "PLAYWRIGHT_MCP_WRAPPER": ("common.browser_automation_steps", "PLAYWRIGHT_MCP_WRAPPER"),
}


def __getattr__(name: str) -> Any:
    spec = _LAZY_IMPORTS.get(name)
    if spec is not None:
        module_name, attr_name = spec
        module = import_module(module_name)
        value = module if attr_name is None else getattr(module, attr_name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _lazy(name: str) -> Any:
    value = globals().get(name)
    if value is not None:
        return value
    return __getattr__(name)


def browser_registration(engine: str) -> tuple[str, list[str]]:
    """Keep the default Chromium server and opt-in Firefox server distinct."""
    if engine not in ("chromium", "firefox"):
        raise ValueError("Browser engine must be chromium or firefox")
    server_name = _lazy("PLAYWRIGHT_MCP_SERVER_NAME")
    wrapper = _lazy("PLAYWRIGHT_MCP_WRAPPER")
    if engine == "chromium":
        return server_name, [wrapper]
    return server_name + "-firefox", [wrapper, "--engine", "firefox"]


def registration_status(registrations: dict[str, bool | None]) -> bool | None:
    """Keep an unavailable configuration parser distinct from a missing entry."""
    if any(value is True for value in registrations.values()):
        return True
    return None if any(value is None for value in registrations.values()) else False


def browser_registrations(engine: str, home: str | None = None, *, wrapper: str | None = None) -> dict[str, bool | None]:
    """Inspect configuration only; registration does not prove session exposure."""
    name, command = browser_registration(engine)
    if wrapper is not None:
        command[0] = wrapper
    home = home or os.path.expanduser("~")
    codex: bool | None = False
    try:
        # Older Python hosts cannot parse TOML reliably; report unknown there.
        import tomllib
    except ImportError:
        codex = None
    else:
        try:
            descriptor = os.open(os.path.join(home, ".codex", "config.toml"),
                                 os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, encoding="utf-8") as source:
                if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                    raise ValueError("Codex config must be a regular file")
                content = source.read(256 * 1024 + 1)
                if len(content) > 256 * 1024:
                    raise ValueError("Codex config is too large")
                config = tomllib.loads(content)
            entry = config.get("mcp_servers", {}).get(name, {})
            codex = (entry.get("command") == command[0]
                     and entry.get("args", []) == command[1:]
                     and entry.get("enabled", True) is True)
        except (OSError, ValueError, AttributeError):
            pass
    opencode = False
    try:
        directory = os.path.join(home, ".config", "opencode")
        for filename in ("opencode.jsonc", "opencode.json"):
            path = os.path.join(directory, filename)
            if os.path.lexists(path):
                from common.browser_automation_steps import _load_opencode_config
                from lib.opencode_config import opencode_browser_registered

                registered = opencode_browser_registered(_load_opencode_config(path), name, command)
                if registered is not None:
                    opencode = registered
                    break
    except (OSError, ValueError, AttributeError):
        pass
    return {"codex": codex, "opencode": opencode}


def register_browser_agent(engine: str, agent_tool: str) -> None:
    """Register an already verified runtime for the invoking user's agent."""
    from lib.validation import validate_filesystem_path

    name, command = browser_registration(engine)
    home = os.path.expanduser("~")
    validate_filesystem_path(home, must_exist=True)
    if os.stat(home).st_uid != os.geteuid():
        raise ValueError("Browser registration must run as the owner of the agent home")
    if agent_tool == "codex":
        shutil_mod = globals().get("shutil") or __getattr__("shutil")
        executable = shutil_mod.which("codex")
        if not executable:
            raise ValueError("Codex is not on PATH")
        environment = {**os.environ, "CODEX_HOME": os.path.join(home, ".codex")}
        run_fn = globals().get("run") or __getattr__("run")
        run_fn([executable, "mcp", "add", name, "--", *command], capture_output=True, timeout=30, env=environment)
    elif agent_tool == "opencode":
        from common.agent_steps import _ensure_agent_directory, _reject_symlinked_agent_destination
        from common.browser_automation_steps import _load_opencode_config, _opencode_config_path
        from lib.atomic_io import DEFAULT_JSON_MAX_BYTES, write_json_atomic
        from lib.opencode_config import register_opencode_browser

        directory = os.path.join(home, ".config", "opencode")
        _ensure_agent_directory(directory)
        _reject_symlinked_agent_destination(directory)
        path = _opencode_config_path(directory)
        config = _load_opencode_config(path) if os.path.lexists(path) else {}
        if register_opencode_browser(config, name, command):
            write_json_atomic(path, config, mode=0o600, sort_keys=True, max_bytes=DEFAULT_JSON_MAX_BYTES)
    else:
        raise ValueError("Browser registration requires codex or opencode")
