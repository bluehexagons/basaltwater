"""Redacted, durable readiness evidence for agent hosts."""

from __future__ import annotations

import json
import os
import re
import stat
from datetime import datetime, timezone
from typing import Any, Optional

from lib.atomic_io import write_json_atomic
from lib.agent_containers import sanitize_container_storage
from lib.agent_resources import sanitize_t3_resources, sanitize_workload_limits
from lib.t3code_runtime import is_t3_service_version
from lib.types import JSONDict
from lib.validation import validate_filesystem_path


_READINESS_STATE_RELATIVE = os.path.join(
    ".local",
    "state",
    "basaltwater",
    "agent-readiness.json",
)
_BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"
_BOOT_ID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)
_MAX_RECORD_BYTES = 256 * 1024
_TRIGGERS = frozenset(("agent_update", "manual", "t3_setup"))
_BROWSER_LAUNCHER_FEATURES = (
    "browser_selection",
    "private_evidence",
    "bounded_evidence",
    "coordinate_input",
    "webgl_settle_delay",
    "service_node",
)
_BROWSER_WORKFLOW_SKILLS = frozenset(
    (
        "basaltwater-browser-testing",
        "basaltwater-playwright-testing",
        "basaltwater-t3-preview-testing",
    )
)
_BROWSER_ISSUES = frozenset(
    (
        "launchers_missing",
        "launchers_unsafe",
        "launchers_unverified",
        "managed_defaults_stale",
        "mcp_browser_selection_missing",
        "registration_missing",
        "registration_unverified",
        "smoke_test_failed",
        "stale_processes",
        "workflow_skill_missing_or_stale",
    )
)
_BROWSER_REMEDIATIONS = frozenset(
    (
        "inspect_launcher_security_then_rerun_saved_setup",
        "verify_launchers_from_host",
        "use_python_with_toml_support",
        "rerun_setup_with_browser_automation",
        "rerun_saved_setup",
        "inspect_browser_runtime",
        "restart_agent_sessions",
    )
)
_DEVELOPMENT_ISSUES = frozenset(
    (
        "godot_unusable",
        "go_unusable",
        "gofmt_missing",
        "go_c_compiler_missing",
        "node_default_missing",
        "node_default_unsupported",
        "node_npm_missing",
        "node_pnpm_missing",
        "native_selection_unsafe",
        "native_command_missing",
        "native_module_missing",
    )
)
_DEVELOPMENT_TOOLCHAIN_FIELDS = {
    "godot": ("installed", "healthy", "version", "export_templates", "web_templates"),
    "go": ("installed", "healthy", "version", "gofmt", "cgo_enabled", "c_compiler"),
    "node": ("installed", "healthy", "version", "npm", "pnpm", "corepack"),
    "native": ("installed", "healthy", "selected"),
}


def _within(path: str, parent: str) -> bool:
    try:
        resolved_parent = os.path.realpath(parent)
        return (
            os.path.commonpath((os.path.realpath(path), resolved_parent))
            == resolved_parent
        )
    except ValueError:
        return False


def _state_path(home: str) -> str:
    user_home = os.path.abspath(os.path.expanduser(home))
    path = os.path.join(user_home, _READINESS_STATE_RELATIVE)
    validate_filesystem_path(path, must_exist=False)
    return path


def _boot_id(path: str = _BOOT_ID_PATH) -> Optional[str]:
    try:
        with open(path, encoding="ascii") as file_obj:
            value = file_obj.read(64).strip().lower()
    except (OSError, UnicodeError):
        return None
    return value if _BOOT_ID_RE.fullmatch(value) else None


def _safe_mapping(value: Any) -> JSONDict:
    return dict(value) if isinstance(value, dict) else {}


def _sanitize_browser_processes(value: Any) -> JSONDict:
    processes = _safe_mapping(value)
    sanitized: JSONDict = {}
    for key in ("total", "stale"):
        count = processes.get(key)
        if type(count) is int and count >= 0:
            sanitized[key] = count
    if isinstance(processes.get("inspected"), bool):
        sanitized["inspected"] = processes["inspected"]
    return sanitized


def _sanitize_credential_status(value: Any) -> JSONDict:
    status = _safe_mapping(value)
    return {
        key: status.get(key)
        for key in (
            "status",
            "auth_mode",
            "last_refresh",
            "last_refresh_age_seconds",
            "access_token_issued_at",
            "access_token_expires_at",
            "access_token_expired",
            "refresh_token_present",
            "api_key_present",
            "console_oauth_present",
            "zen_api_key_present",
            "go_api_key_present",
            "warnings",
        )
        if key in status
    }


def _sanitize_tool(record: JSONDict) -> JSONDict:
    sanitized = {
        key: record.get(key)
        for key in (
            "tool",
            "installed",
            "version",
            "healthy",
            "credential",
            "credential_healthy",
        )
        if key in record
    }
    if "credential_status" in record:
        sanitized["credential_status"] = _sanitize_credential_status(
            record.get("credential_status")
        )
    if isinstance(record.get("required"), bool):
        sanitized["required"] = record["required"]
    return sanitized


def sanitize_agent_storage(value: Any) -> JSONDict:
    """Keep only fixed storage labels, numeric observations and coverage states."""
    from lib.agent_storage_inventory import HOST_STORAGE_ROOTS

    storage = _safe_mapping(value)
    sizes = _safe_mapping(storage.get("size_bytes"))
    statuses = _safe_mapping(storage.get("size_status"))
    count = storage.get("codex_release_count")
    return {
        "size_bytes": {name: size if type(size) is int and size >= 0 else None
                       for name, size in sizes.items() if name in HOST_STORAGE_ROOTS},
        "size_status": {name: status for name, status in statuses.items()
                        if name in HOST_STORAGE_ROOTS and status in ("measured", "absent", "partial", "unavailable")},
        "codex_release_count": count if type(count) is int and count >= 0 else None,
    }


def _sanitize_host(record: JSONDict) -> JSONDict:
    disk = _safe_mapping(record.get("disk"))
    github = record.get("github_credential")
    return {
        "capability": "host",
        **({"github_credential": github} if github in ("ready", "missing", "rejected", "unverified") else {}),
        "healthy": record.get("healthy") is True,
        "status": record.get("status"),
        "memory": _safe_mapping(record.get("memory")),
        "disk": {key: value for key, value in disk.items() if key != "path"},
        "agent_storage": sanitize_agent_storage(record.get("agent_storage")),
        "container_storage": sanitize_container_storage(record.get("container_storage")),
        "workload_limits": sanitize_workload_limits(record.get("workload_limits")),
        "t3_service": sanitize_t3_resources(record.get("t3_service")),
        "maintenance": _safe_mapping(record.get("maintenance")),
        "maintenance_hold": _safe_mapping(record.get("maintenance_hold")),
        "reboot_pending": record.get("reboot_pending") is True,
        "warnings": list(record.get("warnings", []))
        if isinstance(record.get("warnings"), list)
        else [],
        "errors": list(record.get("errors", []))
        if isinstance(record.get("errors"), list)
        else [],
    }


def sanitize_development_readiness(record: JSONDict) -> JSONDict:
    """Share path-free toolchain evidence across readiness and support reports."""
    from lib.game_development import NATIVE_COMMANDS, NATIVE_MODULES, SOURCE_MODULES, _VERSION

    raw_toolchains = _safe_mapping(record.get("toolchains"))
    raw_issues = record.get("issues")
    issues = (
        [issue for issue in raw_issues if isinstance(issue, str) and issue in _DEVELOPMENT_ISSUES]
        if isinstance(raw_issues, list) else []
    )
    toolchains = {
        name: {field: toolchain.get(field) for field in fields if field in toolchain}
        for name, fields in _DEVELOPMENT_TOOLCHAIN_FIELDS.items()
        if isinstance(toolchain := raw_toolchains.get(name), dict)
    }
    if "native" in toolchains:
        native = raw_toolchains["native"]
        toolchains["native"].update({
            "installed": native.get("installed") is True,
            "healthy": native.get("healthy") is True,
            "selected": native.get("selected") if type(native.get("selected")) is bool else None,
            "commands": {name: value for name, value in _safe_mapping(native.get("commands")).items()
                         if name in NATIVE_COMMANDS and type(value) is bool},
            "modules": {name: value for name, value in _safe_mapping(native.get("modules")).items()
                        if name in NATIVE_MODULES and (value is None or isinstance(value, str) and _VERSION.fullmatch(value))},
            "project_bootstrap_required": [name for name in native.get("project_bootstrap_required", [])
                                           if isinstance(name, str) and name in SOURCE_MODULES]
            if isinstance(native.get("project_bootstrap_required"), list) else [],
        })
        if native.get("module_probe_source") == "host-pkg-config":
            toolchains["native"]["module_probe_source"] = "host-pkg-config"
    return {
        "installed": record.get("installed") is True,
        "healthy": record.get("healthy") is True,
        "issues": issues,
        "toolchains": toolchains,
    }


def sanitize_browser_context(record: JSONDict) -> JSONDict:
    """Retain only the known managed-Chromium integration doctor's context."""
    return {field: record.get(field) if record.get(field) in allowed else None
            for field, allowed in (("engine", ("chromium",)), ("context", ("managed", "managed-mcp")),
                                   ("network_origin", ("host",)))}


def _sanitize_capability(record: JSONDict) -> Optional[JSONDict]:
    capability = record.get("capability")
    if capability == "host":
        return _sanitize_host(record)
    if capability == "t3code":
        sanitized = {
            "capability": "t3code",
            "healthy": record.get("healthy") is True,
            "status": record.get("status"),
            "checks": _safe_mapping(record.get("checks")),
            "required_checks": list(record["required_checks"])
            if isinstance(record.get("required_checks"), list)
            else list(_safe_mapping(record.get("checks"))),
            "warnings": [warning for warning in record.get("warnings", []) if isinstance(warning, str)]
            if isinstance(record.get("warnings"), list)
            else [],
            "version": record.get("version"),
            "fixes": list(record.get("fixes", []))
            if isinstance(record.get("fixes"), list)
            else [],
        }
        running_version = record.get("running_version")
        if isinstance(running_version, str) and len(running_version) <= 80 and is_t3_service_version(running_version):
            sanitized["running_version"] = running_version
        return sanitized
    if capability == "browser":
        launcher_features = _safe_mapping(record.get("launcher_features"))
        running_processes = _sanitize_browser_processes(
            record.get("running_processes")
        )
        raw_issues = record.get("issues")
        issues = (
            [
                issue
                for issue in raw_issues
                if isinstance(issue, str) and issue in _BROWSER_ISSUES
            ]
            if isinstance(raw_issues, list)
            else []
        )
        remediation = record.get("remediation")
        raw_workflow_skills = record.get("workflow_skills")
        workflow_skills = (
            [
                skill_name
                for skill_name in raw_workflow_skills
                if isinstance(skill_name, str)
                and skill_name in _BROWSER_WORKFLOW_SKILLS
            ]
            if isinstance(raw_workflow_skills, list)
            else []
        )
        return {
            "capability": "browser",
            **sanitize_browser_context(record),
            "healthy": record.get("healthy") is True,
            "installed": record.get("installed") is True,
            "launchers_secure": record.get("launchers_secure")
            if type(record.get("launchers_secure")) is bool else None,
            "launcher_features": {
                feature: launcher_features.get(feature) is True
                for feature in _BROWSER_LAUNCHER_FEATURES
                if feature in launcher_features
            },
            "managed_defaults": record.get("managed_defaults") is True,
            "running_processes": running_processes,
            "registrations": _safe_mapping(record.get("registrations")),
            "workflow_skills": workflow_skills,
            "workflow_skill_ready": record.get("workflow_skill_ready") is True,
            "configured": record.get("configured") is True,
            "smoke_test": record.get("smoke_test"),
            "issues": issues,
            "remediation": (
                remediation
                if isinstance(remediation, str)
                and remediation in _BROWSER_REMEDIATIONS
                else None
            ),
        }
    if capability == "development":
        return {"capability": "development", **sanitize_development_readiness(record)}
    return None


def build_agent_readiness_record(
    tools: list[JSONDict],
    capabilities: list[JSONDict],
    *,
    trigger: str,
    now: Optional[datetime] = None,
    boot_id_path: str = _BOOT_ID_PATH,
) -> JSONDict:
    """Build one redacted record from already-collected doctor results."""
    if trigger not in _TRIGGERS:
        raise ValueError(f"Unsupported agent readiness trigger: {trigger}")
    sanitized_tools = [_sanitize_tool(record) for record in tools]
    sanitized_capabilities = [
        sanitized
        for record in capabilities
        if (sanitized := _sanitize_capability(record)) is not None
    ]
    tools_healthy = all(
        record.get("required") is False
        or (
            record.get("installed") is True
            and record.get("healthy") is not False
            and record.get("credential_healthy") is not False
        )
        for record in sanitized_tools
    )
    capabilities_healthy = all(
        record.get("healthy") is True for record in sanitized_capabilities
    )
    recorded_at = now or datetime.now(timezone.utc)
    if recorded_at.tzinfo is None:
        raise ValueError("Agent readiness time must include a timezone")
    return {
        "schema_version": 1,
        "recorded_at": recorded_at.astimezone(timezone.utc)
        .isoformat()
        .replace("+00:00", "Z"),
        "trigger": trigger,
        "boot_id": _boot_id(boot_id_path),
        "healthy": tools_healthy and capabilities_healthy,
        "tools": sanitized_tools,
        "capabilities": sanitized_capabilities,
        "privacy": {
            "paths_included": False,
            "log_contents_included": False,
            "user_identity_included": False,
            "credential_contents_included": False,
            "repository_contents_included": False,
            "process_details_included": False,
        },
    }


def write_agent_readiness_record(record: JSONDict, *, home: str) -> str:
    """Atomically replace the current user's private readiness record."""
    user_home = os.path.abspath(os.path.expanduser(home))
    validate_filesystem_path(user_home, must_exist=True)
    try:
        owner_uid = os.stat(user_home).st_uid
    except OSError as exc:
        raise RuntimeError(f"Could not inspect agent home: {user_home}") from exc
    if owner_uid != os.geteuid():
        raise RuntimeError("Agent readiness must be recorded by the home owner")

    path = _state_path(user_home)
    parent = os.path.dirname(path)
    if not _within(parent, user_home):
        raise RuntimeError("Agent readiness state must remain below the user's home")
    os.makedirs(parent, mode=0o700, exist_ok=True)
    if os.path.islink(parent) or not _within(parent, user_home):
        raise RuntimeError("Agent readiness state directory is unsafe")
    os.chmod(parent, 0o700)
    write_json_atomic(path, record, mode=0o600, sort_keys=True)
    return path


def record_agent_readiness(
    tools: list[JSONDict],
    capabilities: list[JSONDict],
    *,
    trigger: str,
    home: Optional[str] = None,
    now: Optional[datetime] = None,
    boot_id_path: str = _BOOT_ID_PATH,
) -> JSONDict:
    """Build and persist a readiness record."""
    user_home = os.path.abspath(home or os.path.expanduser("~"))
    record = build_agent_readiness_record(
        tools,
        capabilities,
        trigger=trigger,
        now=now,
        boot_id_path=boot_id_path,
    )
    write_agent_readiness_record(record, home=user_home)
    return record


def load_agent_readiness_record(
    *,
    home: Optional[str] = None,
    boot_id_path: str = _BOOT_ID_PATH,
) -> Optional[JSONDict]:
    """Load the private record and report whether it is from this boot."""
    user_home = os.path.abspath(home or os.path.expanduser("~"))
    path = _state_path(user_home)
    descriptor = -1
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY | os.O_CLOEXEC | getattr(os, "O_NOFOLLOW", 0),
        )
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RuntimeError("Could not safely read the agent readiness record") from exc
    try:
        metadata = os.fstat(descriptor)
        resolved_descriptor = os.path.realpath(f"/proc/self/fd/{descriptor}")
        home_owner = os.stat(user_home).st_uid
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != home_owner
            or stat.S_IMODE(metadata.st_mode) & 0o077
            or metadata.st_size > _MAX_RECORD_BYTES
            or not _within(resolved_descriptor, user_home)
        ):
            raise RuntimeError("Agent readiness record permissions or location are unsafe")
        with os.fdopen(descriptor, encoding="utf-8") as file_obj:
            descriptor = -1
            payload = file_obj.read(_MAX_RECORD_BYTES + 1)
        if len(payload.encode("utf-8")) > _MAX_RECORD_BYTES:
            raise RuntimeError("Agent readiness record exceeds its size limit")
        value = json.loads(payload)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("Agent readiness record is invalid") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if (
        not isinstance(value, dict)
        or value.get("schema_version") != 1
        or not isinstance(value.get("tools"), list)
        or not isinstance(value.get("capabilities"), list)
    ):
        raise RuntimeError("Agent readiness record has an unsupported schema")
    record = dict(value)
    current_boot_id = _boot_id(boot_id_path)
    recorded_boot_id = record.get("boot_id")
    record["current_boot"] = (
        current_boot_id == recorded_boot_id
        if current_boot_id is not None and isinstance(recorded_boot_id, str)
        else None
    )
    return record


def format_agent_readiness_record(record: JSONDict) -> str:
    """Render a concise path-free readiness history summary."""
    current_boot = record.get("current_boot")
    boot_status = (
        "current"
        if current_boot is True
        else "previous"
        if current_boot is False
        else "unknown"
    )
    lines = [
        "Last agent readiness record",
        f"  result: {'healthy' if record.get('healthy') is True else 'UNHEALTHY'}",
        f"  recorded: {record.get('recorded_at') or 'unknown'}",
        f"  trigger: {record.get('trigger') or 'unknown'}",
        f"  boot: {boot_status}",
        f"  tools: {len(record.get('tools', []))}",
        f"  capabilities: {len(record.get('capabilities', []))}",
    ]
    return "\n".join(lines)
