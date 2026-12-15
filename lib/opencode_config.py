"""Shared parsing for OpenCode settings on the controller and target."""

from __future__ import annotations

from lib.atomic_io import parse_json
from lib.types import JSONDict


def _strip_jsonc_comments(content: str) -> str:
    """Remove JSONC comments without interpreting comment markers in strings."""
    output: list[str] = []
    index = 0
    in_string = False
    escaped = False
    while index < len(content):
        character = content[index]
        if in_string:
            output.append(character)
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
            index += 1
            continue

        if character == '"':
            in_string = True
            output.append(character)
            index += 1
        elif character == "/" and index + 1 < len(content) and content[index + 1] == "/":
            index += 2
            while index < len(content) and content[index] not in "\r\n":
                index += 1
        elif character == "/" and index + 1 < len(content) and content[index + 1] == "*":
            # A comment is whitespace, not token concatenation (1/*x*/2 must
            # remain invalid JSONC instead of silently becoming 12).
            output.append(" ")
            index += 2
            while index + 1 < len(content) and content[index:index + 2] != "*/":
                if content[index] in "\r\n":
                    output.append(content[index])
                index += 1
            if index + 1 >= len(content):
                raise ValueError("Unterminated JSONC block comment")
            index += 2
        else:
            output.append(character)
            index += 1
    return "".join(output)


def _strip_jsonc_trailing_commas(content: str) -> str:
    """Remove trailing commas without changing commas inside JSON strings."""
    output: list[str] = []
    index = 0
    in_string = False
    escaped = False
    while index < len(content):
        character = content[index]
        if in_string:
            output.append(character)
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
            index += 1
            continue

        if character == '"':
            in_string = True
            output.append(character)
            index += 1
            continue
        if character == ",":
            lookahead = index + 1
            while lookahead < len(content) and content[lookahead].isspace():
                lookahead += 1
            if lookahead < len(content) and content[lookahead] in "}]":
                index += 1
                continue
        output.append(character)
        index += 1
    return "".join(output)


def parse_opencode_config(content: str) -> JSONDict:
    """Accept comments and trailing commas but reject ambiguous settings."""
    normalized = _strip_jsonc_trailing_commas(_strip_jsonc_comments(content))
    loaded = parse_json(normalized)
    if not isinstance(loaded, dict):
        raise ValueError("OpenCode config must contain a JSON object")
    return loaded


def _mcp_tables(config: JSONDict) -> tuple[JSONDict, JSONDict | None]:
    """OpenCode 2 accepts legacy and native server definitions in one document."""
    mcp = config.get("mcp", {})
    if not isinstance(mcp, dict):
        raise ValueError("OpenCode config 'mcp' entry must contain a JSON object")
    servers = mcp.get("servers", {})
    if not isinstance(servers, dict):
        raise ValueError("OpenCode config 'mcp.servers' entry must contain a JSON object")
    native = "servers" in mcp or "policies" in config or "providers" in config
    return mcp, servers if native else None


def opencode_browser_registered(config: JSONDict, name: str, command: list[str]) -> bool | None:
    """Return None for a missing entry so an earlier config layer can supply it."""
    mcp, servers = _mcp_tables(config)
    if servers is not None and name in servers:
        entry = servers[name]
    elif name in mcp:
        entry = mcp[name]
        servers = None
    else:
        return None
    if not isinstance(entry, dict) or entry.get("type") != "local" or entry.get("command") != command:
        return False
    if servers is not None:
        timeout = entry.get("timeout")
        return (entry.get("disabled", False) is False and isinstance(timeout, dict)
                and all(timeout.get(key) == 30000 for key in ("startup", "catalog", "execution")))
    return entry.get("enabled", True) is True and entry.get("timeout") == 30000


def register_opencode_browser(config: JSONDict, name: str, command: list[str]) -> bool:
    """Preserve working JSONC files and avoid a legacy entry hidden by a native one."""
    mcp, servers = _mcp_tables(config)
    duplicate = servers is not None and name in servers and name in mcp
    if not duplicate and opencode_browser_registered(config, name, command):
        return False
    entry = {"type": "local", "command": command}
    if servers is None:
        # This form works on both majors when the file has no v2 fields.
        mcp[name] = {**entry, "enabled": True, "timeout": 30000}
    else:
        mcp.pop(name, None)
        servers[name] = {**entry, "disabled": False, "timeout": {"startup": 30000, "catalog": 30000, "execution": 30000}}
        mcp["servers"] = servers
    config["mcp"] = mcp
    return True
