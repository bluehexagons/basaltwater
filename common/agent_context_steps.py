"""Retire owned context limits and preserve user preferences.

The same step lets a vendor-installed OpenCode 2 update itself in the standard
posture, matching Claude Code's background updater.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import pwd
import re
import shutil
import stat
import tomllib

from lib.agent.context_state import (
    context_digest, context_lock, context_paths, context_projection,
    read_context_state, remove_context_paths, save_context_state,
)
from lib.atomic_io import parse_json, write_text_atomic
from lib.config import SetupConfig
from lib.remote_utils import is_dry_run, run
from lib.types import JSONDict
from lib.validation import validate_filesystem_path
from lib.validators import validate_username


_MAX_BYTES = 1024 * 1024
_CODEX_BEGIN = "# Begin Basaltwater context defaults\n"
_CODEX_END = "# End Basaltwater context defaults\n"


def _read(path: Path, uid: int) -> str | None:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != uid:
            raise ValueError(f"Expected an owned, singly linked configuration file: {path}")
        content = stream.read(_MAX_BYTES + 1)
    if len(content) > _MAX_BYTES:
        raise ValueError(f"Agent configuration exceeds {_MAX_BYTES} bytes: {path}")
    return content.decode("utf-8")


def _prepare_path(path: Path, home: Path, uid: int, gid: int) -> None:
    validate_filesystem_path(str(path))
    if not home.is_absolute() or home == Path("/") or not path.is_relative_to(home):
        raise ValueError("Expected agent configuration inside an absolute user home")
    for parent in reversed(path.parents):
        if parent.is_symlink() or parent.exists() and not parent.is_dir():
            raise ValueError(f"Unsafe agent configuration directory: {parent}")
        if parent == home or home in parent.parents:
            if not parent.exists():
                parent.mkdir(mode=0o700)
                os.chown(parent, uid, gid)
            if parent.stat().st_uid != uid:
                raise ValueError(f"Agent configuration directory belongs to another user: {parent}")


def _codex_block(value: JSONDict) -> str:
    return _CODEX_BEGIN + "".join(f"{key} = {json.dumps(value[key])}\n" for key in sorted(value)) + _CODEX_END


def _seed_locked(path: Path, tool: str, account: pwd.struct_passwd, state_path: Path) -> None:
    previous = _read(path, account.pw_uid)
    state = read_context_state(_read(state_path, account.pw_uid), tool)
    if tool == "codex":
        value = tomllib.loads(previous or "")
    else:
        value = parse_json(previous) if previous is not None else {}
        if not isinstance(value, dict):
            raise ValueError(f"Agent configuration must contain a JSON object: {path}")
    projection = context_projection(value, tool)
    digest = context_digest(projection)
    state = state or {"version": 1, "tool": tool, "overridden": False, "active": None, "pending": None}
    active = state.get("active")
    if state.get("pending") and state["pending"]["digest"] == digest:
        active = state["pending"]
    elif active is not None and active["digest"] != digest:
        state["overridden"] = True
    if state["overridden"] or active is None and projection:
        state.update(overridden=True, active=None, pending=None)
        save_context_state(state_path, state, account.pw_uid, account.pw_gid)
        print(f"  ✓ Preserved user context policy: {path}; managed refresh is disabled for this file")
        return

    if active is None:
        return

    if sorted(active["paths"]) != sorted(context_paths(projection)):
        raise ValueError(f"Managed context paths do not match recorded configuration: {state_path}")

    old_block = _codex_block(projection) if active["paths"] and tool == "codex" else ""
    if old_block and not (previous or "").startswith(old_block):
        state.update(overridden=True, active=None, pending=None)
        save_context_state(state_path, state, account.pw_uid, account.pw_gid)
        print(f"  ✓ Preserved edited Codex context block: {path}")
        return
    remove_context_paths(value, active["paths"])
    projection = context_projection(value, tool)
    record = {"digest": context_digest(projection), "paths": context_paths(projection)}
    if record["digest"] == digest:
        state.update(active=record, pending=None)
        save_context_state(state_path, state, account.pw_uid, account.pw_gid)
        print(f"  ✓ Managed context defaults are current: {path}")
        return
    if tool == "codex":
        content = (previous or "")[len(old_block):]
        tomllib.loads(content)
    else:
        content = json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    if len(content.encode("utf-8")) > _MAX_BYTES:
        raise ValueError(f"Updated agent configuration exceeds {_MAX_BYTES} bytes: {path}")
    # Journal before replacing configuration. Either the old or new digest can
    # be recovered after interruption; any third value is treated as user work.
    state["pending"] = record
    save_context_state(state_path, state, account.pw_uid, account.pw_gid)
    if _read(path, account.pw_uid) != previous:
        raise RuntimeError(f"Agent configuration changed during setup; retry: {path}")
    write_text_atomic(str(path), content, mode=0o600, uid=account.pw_uid, gid=account.pw_gid)
    state.update(active=record, pending=None)
    save_context_state(state_path, state, account.pw_uid, account.pw_gid)
    print(f"  ✓ Refreshed managed context defaults: {path}")


def _seed(path: Path, tool: str, account: pwd.struct_passwd) -> None:
    _prepare_path(path, Path(account.pw_dir), account.pw_uid, account.pw_gid)
    state_path = path.with_name(f".{path.name}.basaltwater-context.json")
    with context_lock(path.with_name(f".{path.name}.basaltwater-context.lock"), account.pw_uid, account.pw_gid):
        _seed_locked(path, tool, account, state_path)


def _opencode_search_path(account: pwd.struct_passwd) -> str:
    return os.pathsep.join((os.path.join(account.pw_dir, ".local/bin"),
                            os.path.join(account.pw_dir, ".opencode/bin"),
                            os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")))


def _opencode_executable(config: SetupConfig, account: pwd.struct_passwd) -> str | None:
    if os.geteuid() == account.pw_uid:
        executable = shutil.which("opencode", path=_opencode_search_path(account))
    else:
        from common.agent_steps import _tool_path

        executable = _tool_path(config, "opencode")
    if executable:
        validate_filesystem_path(executable)
    return executable


def _opencode_update_major(config: SetupConfig, account: pwd.struct_passwd) -> int:
    """Qualify the installed CLI for the managed update preference."""
    from lib.opencode_version import MINIMUM_V2, opencode_version

    executable = _opencode_executable(config, account)
    if not executable:
        raise RuntimeError("OpenCode update setup requires an installed OpenCode CLI")
    command = ["env", "-i", f"HOME={account.pw_dir}", f"USER={config.username}",
               f"LOGNAME={config.username}", f"PATH={_opencode_search_path(account)}", "NO_COLOR=1",
               executable, "--version"]
    if os.geteuid() != account.pw_uid:
        command = ["runuser", "-u", config.username, "--", *command]
    result = run(command, capture_output=True, check=False, timeout=20)
    version = opencode_version(result.stdout or "")
    if result.returncode or not version or not (
        (1, 19, 0) <= version < (2, 0, 0) or MINIMUM_V2 <= version < (3, 0, 0)
    ):
        raise RuntimeError("Updates require qualified OpenCode 2.x >= 2.5.1 or legacy 1.x >= 1.19.0. "
                           "Update through setup or the owning package manager.")
    return version[0]


def _retire_opencode_context(account: pwd.struct_passwd) -> None:
    """Remove only an unchanged, journal-owned context-limiting plugin."""
    path = Path(account.pw_dir) / ".config/opencode/plugins/basaltwater-context.js"
    _prepare_path(path, Path(account.pw_dir), account.pw_uid, account.pw_gid)
    state_path = path.with_name(".basaltwater-context-state.json")
    with context_lock(path.with_name(".basaltwater-context.lock"), account.pw_uid, account.pw_gid):
        previous = _read(path, account.pw_uid)
        recorded = _read(state_path, account.pw_uid)
        if recorded is None:
            if previous is not None:
                print(f"  ! Preserved untracked OpenCode context plugin: {path}")
            return
        state = parse_json(recorded)
        if (not isinstance(state, dict) or type(state.get("version")) is not int or state["version"] != 1
                    or type(state.get("disabled")) is not bool or "active" not in state or "pending" not in state
                    or any(state[key] is not None and (not isinstance(state[key], str)
                           or re.fullmatch(r"[0-9a-f]{64}", state[key]) is None) for key in ("active", "pending"))):
            raise ValueError(f"Invalid OpenCode context plugin ownership: {state_path}")
        digest = context_digest({"plugin": previous}) if previous is not None else None
        if previous is None:
            if not state["disabled"] and (state["active"] is not None or state["pending"] is not None):
                state.update(active=None, pending=None)
                save_context_state(state_path, state, account.pw_uid, account.pw_gid)
            return
        if state["disabled"] or digest not in (state["active"], state["pending"]):
            print(f"  ! Preserved edited OpenCode context plugin: {path}")
            return
        if _read(path, account.pw_uid) != previous:
            raise RuntimeError(f"OpenCode context plugin changed during setup; retry: {path}")
        path.unlink()
        state.update(active=None, pending=None)
        save_context_state(state_path, state, account.pw_uid, account.pw_gid)
        print(f"  ✓ Retired owned OpenCode context plugin: {path}")


_OPENCODE_CONFIG_LAYERS = ("config.json", "opencode.json", "opencode.jsonc")


def _configure_opencode_updates(config: SetupConfig, account: pwd.struct_passwd, major: int | None) -> None:
    """Let OpenCode 2 install its own releases unless the user chose a policy.

    OpenCode reads ``update`` only from global configuration and defaults to
    notifying. Only a value this step added is ever removed, and only while
    its inserted text is unchanged.
    """
    from lib.opencode_config import add_opencode_auto_update, parse_opencode_config, remove_opencode_auto_update

    home = Path(account.pw_dir)
    directory = home / ".config/opencode"
    state_path = directory / ".basaltwater-update-state.json"
    _prepare_path(state_path, home, account.pw_uid, account.pw_gid)
    with context_lock(directory / ".basaltwater-update.lock", account.pw_uid, account.pw_gid):
        recorded = _read(state_path, account.pw_uid)
        managed = None
        if recorded is not None:
            state = parse_json(recorded)
            if (not isinstance(state, dict) or state.get("version") != 1
                    or state.get("path") not in _OPENCODE_CONFIG_LAYERS):
                raise ValueError(f"Invalid OpenCode update policy ownership: {state_path}")
            managed = state["path"]
        layers: dict[str, str | None] = {}
        chosen = []
        for name in _OPENCODE_CONFIG_LAYERS:
            try:
                layers[name] = content = _read(directory / name, account.pw_uid)
                value = parse_opencode_config(content) if content is not None else {}
            except (OSError, ValueError):
                # A linked or hand-broken file belongs to the user and only
                # this optional policy depends on it.
                print(f"  ! Cannot read {directory / name}; leaving OpenCode's update policy unchanged")
                return
            if "update" in value or "autoupdate" in value:
                chosen.append(name)
        owned = (managed is not None and chosen == [managed]
                 and remove_opencode_auto_update(layers[managed] or "") is not None)

        if config.harden_agent:
            if owned:
                path = directory / managed
                content = remove_opencode_auto_update(layers[managed] or "")
                if _read(path, account.pw_uid) != layers[managed]:
                    raise RuntimeError(f"OpenCode configuration changed during setup; retry: {path}")
                write_text_atomic(str(path), content, mode=0o600, uid=account.pw_uid, gid=account.pw_gid)
                print(f"  ✓ Removed the OpenCode automatic update setting setup added: {path}")
            elif managed is not None and chosen:
                print(f"  ! OpenCode's update setting was edited after setup added it; review {directory / managed}")
            state_path.unlink(missing_ok=True)
            return
        if owned:
            print(f"  ✓ OpenCode installs its own updates: {directory / managed}")
            return
        if chosen:
            state_path.unlink(missing_ok=True)
            print(f"  ✓ Preserved user OpenCode update policy: {directory / chosen[-1]}")
            return

        executable = _opencode_executable(config, account)
        if executable != str(home / ".opencode/bin/opencode"):
            print("  OpenCode is not a vendor install in ~/.opencode/bin; leaving its update policy unchanged")
            return
        if major is None:
            try:
                major = _opencode_update_major(config, account)
            except RuntimeError:
                major = None
        if major != 2:
            print("  OpenCode automatic updates need a qualified OpenCode 2 install; leaving its policy unchanged")
            return
        name = "opencode.jsonc" if layers["opencode.jsonc"] is not None else "opencode.json"
        path = directory / name
        content = add_opencode_auto_update(layers[name])
        if len(content.encode("utf-8")) > _MAX_BYTES:
            raise ValueError(f"Updated agent configuration exceeds {_MAX_BYTES} bytes: {path}")
        # Record ownership first. An interrupted write leaves no policy, so the
        # next run adds it again instead of mistaking it for a user's choice.
        write_text_atomic(str(state_path), json.dumps({"version": 1, "path": name}) + "\n",
                          mode=0o600, uid=account.pw_uid, gid=account.pw_gid)
        if _read(path, account.pw_uid) != layers[name]:
            raise RuntimeError(f"OpenCode configuration changed during setup; retry: {path}")
        write_text_atomic(str(path), content, mode=0o600, uid=account.pw_uid, gid=account.pw_gid)
    print(f"  ✓ OpenCode will install its own updates: {path}; a running T3 server keeps its version until restart")


def configure_agent_context_defaults(config: SetupConfig) -> None:
    """Refresh selected providers after payload copying, before any client starts."""
    if config.dry_run or is_dry_run():
        print("  [DRY-RUN] Would refresh owned agent context defaults; preserve user overrides")
        return
    if not validate_username(config.username):
        raise ValueError("Invalid agent username")
    if not any((config.install_codex, config.install_claude, config.install_opencode)):
        return
    account = pwd.getpwnam(config.username)
    home = Path(account.pw_dir)
    if config.install_codex and config.system_type in {"agent_cachyos", "server_wsl"}:
        _seed(home / ".codex/config.toml", "codex", account)
    if config.install_claude:
        _seed(home / ".claude/settings.json", "claude", account)
    if config.install_opencode:
        _retire_opencode_context(account)
        _configure_opencode_updates(config, account, None)
