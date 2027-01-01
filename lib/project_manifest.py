"""Repo-side project manifest (``basaltwater.json``) loader and validation.

A repository MAY ship an ``basaltwater.json`` at its root describing how it should be
built and served. When present, the ``--deploy`` / ``DeploymentOrchestrator``
path uses it as the source of truth, overriding ``detect_project_type()``. When
absent, behavior is unchanged (fully backward compatible).

This module provides repo-side manifest parsing, dataclasses, and strict
validation for ``basaltwater.json`` deploys.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field, replace
from typing import Optional

from lib.types import StrDict, StrList
from lib.atomic_io import read_json_file
from lib.builds.protocol import validate_artifact_path
from lib.validation import (
    validate_environment_variable_name,
    validate_filesystem_path,
    validate_no_control_characters,
    validate_systemd_exec_command,
    validate_network_port,
)
from lib.validators import validate_host
from lib.publishing.languages import parse_publishing

MANIFEST_FILENAME = "basaltwater.json"
SUPPORTED_VERSION = 1
BUILD_REUSE_POLICIES = frozenset({"same-tags", "ignore-tags", "never"})
MIN_PORT = 1024
MAX_PORT = 65535
PUBLIC_UDP_REMEDY = (
    "Only one service on a host can own it. Add public-udp=off to the other deployment's "
    "--deploy source, for example 'URL#branch=NAME&public-udp=off'"
)

_NAME_PATTERN = re.compile(r"^[a-z0-9-]+$")
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}")

# Deploy-time template variables that may appear as ``{{name}}`` in a service
# component's env_file / working_dir / exec and backup settings. The
# orchestrator supplies the concrete values at deploy time.
TEMPLATE_VARS = frozenset({
    "release_dir",   # absolute path of the deployed release
    "base_dir",      # deployment root (e.g. /var/www)
    "name",          # component name
    "service_name",  # systemd unit base name (app-<name>)
    "domain",        # component domain
    "path",          # component URL path
    "web_user",      # service user
    "web_group",     # service group
    "port",          # loopback port
    "binary",        # resolved absolute binary path
    "working_dir",   # resolved working directory
    "env_file",      # resolved EnvironmentFile path
    "shared_dir",    # basaltwater-managed persistent dir for this component
    "data_dir",      # writable data dir under shared_dir (e.g. for SQLite)
})


def has_placeholder(text: str) -> bool:
    """True if text contains any ``{{...}}`` template placeholder."""
    return "{{" in text


def render_template(text: str, context: dict[str, str]) -> str:
    """Substitute ``{{name}}`` placeholders from context.

    Raises ValueError on an unknown variable so typos fail fast instead of
    silently producing a broken path or unit file.
    """
    def replace(match: "re.Match[str]") -> str:
        key = match.group(1)
        if key not in context:
            raise ValueError(f"unknown template variable: {{{{{key}}}}}")
        return context[key]

    return _PLACEHOLDER_RE.sub(replace, text)


def _validate_placeholders(
    text: str, field: str, where: str, extra: frozenset[str] = frozenset(),
) -> None:
    """Reject any ``{{name}}`` not in TEMPLATE_VARS or the caller's extra names."""
    known = TEMPLATE_VARS | extra
    for match in _PLACEHOLDER_RE.finditer(text):
        if match.group(1) not in known:
            raise ValueError(
                f"{where}: {field} references unknown template variable "
                f"{{{{{match.group(1)}}}}}; known: {', '.join(sorted(known))}"
            )
    unmatched = _PLACEHOLDER_RE.sub("", text)
    if "{{" in unmatched or "}}" in unmatched:
        raise ValueError(f"{where}: {field} contains a malformed template placeholder")

_COMMON_FIELDS = {"name", "type", "domain", "path", "build", "env"}
_STATIC_FIELDS = {"output", "artifacts"}
_SPA_FIELDS = {"spa"}
_SERVICE_FIELDS = {
    "binary",
    "exec",
    "artifacts",
    "port",
    "env_file",
    "runtime_binding",
    "runtime_env",
    "reverse_proxy",
    "health",
    "release_check",
    "working_dir",
    "sqlite_backup",
    "backup_retention",
    "public_udp",
}


@dataclass(frozen=True)
class PublicUDP:
    """A directly reachable UDP listener; its hostname is DNS-only guidance."""

    port: int
    hostname: Optional[str] = None


@dataclass
class Component:
    """A single deployable component declared in a manifest."""

    name: str
    type: str
    domain: str
    path: str = "/"
    build: StrList = field(default_factory=list)
    env: StrDict = field(default_factory=dict)
    # static
    output: Optional[str] = None
    # service
    binary: Optional[str] = None
    exec: Optional[str] = None
    port: Optional[int] = None
    env_file: Optional[str] = None
    reverse_proxy: bool = True
    health: Optional[str] = None
    working_dir: Optional[str] = None
    runtime_env: StrDict = field(default_factory=dict)
    sqlite_backup: Optional[str] = None
    backup_retention: int = 10
    public_udp: list[PublicUDP] = field(default_factory=list)
    # static SPA fallback
    spa: bool = False
    # prebuilt packaging/export selection; appended to preserve positional callers
    artifacts: Optional[StrList] = None
    runtime_binding: Optional[str] = None
    # service: command that must succeed before a new release receives traffic
    release_check: Optional[str] = None

    @property
    def is_static(self) -> bool:
        return self.type in {"static", "godot-web"}

    @property
    def is_service(self) -> bool:
        return self.type == "service"


def artifact_paths(component: Component) -> StrList:
    """Return validated repository paths selected for prebuilt packaging.

    This helper does not affect normal manifest deployment behavior. Explicit
    declarations take precedence; otherwise static outputs and built service
    binaries are selected. Exec services can infer a safe release-root argv[0].
    """
    if not isinstance(component, Component):
        raise ValueError("artifact selection requires a Component")
    if not isinstance(component.type, str) or component.type not in {
        "static", "godot-web", "service"
    }:
        raise ValueError(f"unsupported component type for artifacts: {component.type!r}")

    if component.type == "service":
        has_binary = component.binary is not None
        has_exec = component.exec is not None
        if has_binary == has_exec:
            raise ValueError("service component must declare exactly one of binary or exec")

    if component.artifacts is not None:
        return _validate_artifact_paths(
            component.artifacts, component.type, f"component {component.name!r}"
        )

    where = f"component {component.name!r}"
    if component.type in {"static", "godot-web"}:
        default = component.output
    elif component.binary is not None:
        default = component.binary
    else:
        from lib.manifest_serving import _exec_binary_path, _reject_interpreter
        default = _exec_binary_path(component.exec)
        _reject_interpreter(default)
    if not isinstance(default, str) or not default:
        raise ValueError(f"{where}: artifact paths require a non-empty output or binary")
    _require_repo_relative(default, "artifact paths", where)
    # Existing local manifests permit ./dist and other safe redundant segments.
    # Preserve their deployment behavior while selecting canonical exports.
    return _validate_artifact_paths([os.path.normpath(default)], component.type, where)


@dataclass
class WorkflowStep:
    """One literal command in a repository-owned CI workflow."""

    argv: StrList
    directory: str = "."
    env: StrDict = field(default_factory=dict)


@dataclass
class LiveCheck:
    """A repository command that checks what the project has published."""

    step: WorkflowStep
    # Seconds between scheduled runs, or None to run it only on request.
    every: Optional[int] = None
    timeout: int = 600


@dataclass
class Manifest:
    """A parsed, validated ``basaltwater.json``."""

    version: int
    components: list[Component]
    ci: dict[str, list[WorkflowStep]] = field(default_factory=dict)
    publishing: dict = field(default_factory=dict)
    # None keeps marker-based detection; an explicit list replaces it.
    build_runtimes: Optional[StrList] = None
    live_checks: dict[str, LiveCheck] = field(default_factory=dict)
    # When a selected builder's finished build may serve another deployment.
    build_reuse: str = "same-tags"


def load_manifest(repo_path: str) -> Optional[Manifest]:
    """Load and validate the manifest at ``repo_path``, or None if absent.

    Raises ValueError on malformed JSON or any validation failure so callers
    fail fast instead of deploying a half-understood repo.
    """
    manifest_path = os.path.join(repo_path, MANIFEST_FILENAME)
    if not os.path.lexists(manifest_path):
        if os.path.lexists(os.path.join(repo_path, "infra.json")):
            raise ValueError(
                f"Rename infra.json to {MANIFEST_FILENAME} before deployment; "
                "the retired manifest cannot be ignored safely"
            )
        return None

    try:
        data = read_json_file(manifest_path, max_bytes=256 * 1024)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{MANIFEST_FILENAME}: invalid JSON: {exc}") from exc
    except OSError as exc:
        raise ValueError(f"{MANIFEST_FILENAME}: cannot read: {exc}") from exc

    return parse_manifest(data)


def collect_public_udp(deployments: list[tuple[str, Optional[Manifest]]]) -> list[PublicUDP]:
    """Reject competing UDP owners before deployment or firewall mutations."""
    owners: dict[int, str] = {}
    listeners: list[PublicUDP] = []
    for destination, manifest in deployments:
        if manifest is None:
            continue
        for component in manifest.components:
            for listener in component.public_udp:
                owner = f"{destination}/{component.name}"
                if listener.port in owners:
                    raise ValueError(
                        f"Public UDP port {listener.port} is declared by both "
                        f"{owners[listener.port]} and {owner}. {PUBLIC_UDP_REMEDY}"
                    )
                owners[listener.port] = owner
                listeners.append(listener)
    return listeners


def resolve_public_udp(manifest: Optional[Manifest], enabled: bool) -> Optional[Manifest]:
    """Return a copy with ``{{udp_PORT}}`` settled for one deployment.

    An enabled listener renders its port. A disabled one renders ``0`` and loses
    its declaration, so later policy, firewall and unit code sees only literals.
    """
    if manifest is None:
        return None
    components = []
    for component in manifest.components:
        texts = [component.exec or "", *component.runtime_env.values()]
        used = {match.group(1) for text in texts for match in _PLACEHOLDER_RE.finditer(text)}
        values = {}
        for listener in component.public_udp:
            name = f"udp_{listener.port}"
            if not enabled and name not in used:
                raise ValueError(
                    f"component {component.name!r}: public-udp=off cannot disable UDP port {listener.port} "
                    f"because exec and runtime_env do not use {{{{{name}}}}}. Replace the literal port in "
                    "the manifest with that template and make the service treat 0 as disabled"
                )
            values[name] = str(listener.port) if enabled else "0"

        def settle(text: str, values: dict[str, str] = values) -> str:
            return _PLACEHOLDER_RE.sub(lambda match: values.get(match.group(1), match.group(0)), text)

        components.append(replace(
            component,
            exec=None if component.exec is None else settle(component.exec),
            release_check=None if component.release_check is None else settle(component.release_check),
            runtime_env={key: settle(value) for key, value in component.runtime_env.items()},
            public_udp=list(component.public_udp) if enabled else [],
        ))
    return replace(manifest, components=components)


def infer_manifest(repo_path: str) -> Optional[Manifest]:
    """Infer a minimal service manifest from a conventional Go repository.

    Repositories with an explicit ``basaltwater.json`` still take precedence. The
    convention deliberately stays narrow: a Go module with either
    ``cmd/server/main.go`` or a root ``main.go`` gets a buildable service on
    an automatically assigned loopback port. Projects with non-standard entry
    points can provide an explicit manifest without changing basaltwater.
    """
    if not os.path.isfile(os.path.join(repo_path, "go.mod")):
        return None

    entrypoint = ""
    for candidate in ("cmd/server/main.go", "main.go"):
        candidate_path = os.path.join(repo_path, candidate)
        if not os.path.isfile(candidate_path):
            continue
        try:
            with open(candidate_path, "r", encoding="utf-8") as handle:
                if re.search(r"^\s*package\s+main\b", handle.read(), re.MULTILINE):
                    entrypoint = "./" + os.path.dirname(candidate) if os.path.dirname(candidate) else "."
                    break
        except OSError:
            return None

    if not entrypoint:
        return None

    return parse_manifest({
        "version": SUPPORTED_VERSION,
        "components": [{
            "name": "app",
            "type": "service",
            "domain": "{{domain}}",
            "build": (
                "mkdir -p .basaltwater/bin && "
                f"go build -trimpath -ldflags='-s -w' "
                f"-o .basaltwater/bin/app {entrypoint}"
            ),
            "binary": ".basaltwater/bin/app",
            "port": "auto",
            "runtime_env": {
                "HOST": "127.0.0.1",
                "PORT": "{{port}}",
                "LISTEN_ADDR": "127.0.0.1:{{port}}",
            },
        }],
    })


def parse_manifest(data: object) -> Manifest:
    """Validate an already-decoded manifest object into a Manifest."""
    if not isinstance(data, dict):
        raise ValueError(f"{MANIFEST_FILENAME} must be a JSON object")

    _reject_unknown_keys(data, {
        "version", "components", "ci", "publishing", "build_runtimes", "live_checks", "build_reuse",
    }, MANIFEST_FILENAME)

    version = data.get("version")
    if type(version) is not int or version != SUPPORTED_VERSION:
        raise ValueError(
            f"unsupported manifest version: {version!r} (expected {SUPPORTED_VERSION})"
        )

    ci = _parse_ci(data.get("ci", {}))
    publishing = parse_publishing(data["publishing"]) if "publishing" in data else {}
    build_runtimes = _parse_build_runtimes(data["build_runtimes"]) if "build_runtimes" in data else None
    live_checks = _parse_live_checks(data.get("live_checks", {}))
    build_reuse = data.get("build_reuse", "same-tags")
    if not isinstance(build_reuse, str) or build_reuse not in BUILD_REUSE_POLICIES:
        raise ValueError("build_reuse must be same-tags, ignore-tags or never")
    components_raw = data.get("components")
    if not isinstance(components_raw, list) or not (components_raw or ci or publishing or live_checks):
        raise ValueError("'components' must be a non-empty array unless CI, publishing or live checks are declared")
    if len(components_raw) > 100:
        raise ValueError("'components' must contain at most 100 entries")

    components: list[Component] = []
    seen: set[str] = set()
    for index, entry in enumerate(components_raw):
        component = _parse_component(entry, index)
        if component.name in seen:
            raise ValueError(f"duplicate component name: {component.name!r}")
        seen.add(component.name)
        components.append(component)

    return Manifest(version=version, components=components, ci=ci, publishing=publishing,
                    build_runtimes=build_runtimes, live_checks=live_checks, build_reuse=build_reuse)


def _parse_build_runtimes(value: object) -> StrList:
    if not isinstance(value, list) or len(value) > 3:
        raise ValueError("build_runtimes must be an array of go, node, or python")
    runtimes: StrList = []
    for runtime in value:
        if not isinstance(runtime, str) or runtime not in {"go", "node", "python"}:
            raise ValueError("build_runtimes entries must be go, node, or python")
        if runtime in runtimes:
            raise ValueError(f"duplicate build_runtimes entry: {runtime!r}")
        runtimes.append(runtime)
    return runtimes


def _parse_ci(data: object) -> dict[str, list[WorkflowStep]]:
    if not isinstance(data, dict):
        raise ValueError("ci must be an object of install, build, and test workflows")
    _reject_unknown_keys(data, {"install", "build", "test"}, "ci")
    workflows = {}
    for stage, commands in data.items():
        if not isinstance(commands, list) or not 1 <= len(commands) <= 100:
            raise ValueError(f"ci.{stage} must contain 1–100 command objects")
        workflows[stage] = [_parse_step(command, f"ci.{stage}") for command in commands]
    return workflows


def _parse_step(command: object, where: str, extra: frozenset[str] = frozenset()) -> WorkflowStep:
    if not isinstance(command, dict):
        raise ValueError(f"{where} commands must be objects with argv")
    _reject_unknown_keys(command, {"argv", "directory", "env"} | extra, where)
    argv = command.get("argv")
    if not isinstance(argv, list) or not 1 <= len(argv) <= 100:
        raise ValueError(f"{where}.argv must contain 1–100 literal arguments")
    for argument in argv:
        if not isinstance(argument, str) or not argument or len(argument) > 4096:
            raise ValueError(f"{where}.argv arguments must be non-empty strings of at most 4096 characters")
        validate_no_control_characters(argument, f"{where} argument")
    directory = command.get("directory", ".")
    if not isinstance(directory, str) or not directory:
        raise ValueError(f"{where}.directory must be a repository-relative path")
    _require_repo_relative(directory, "directory", where)
    return WorkflowStep(list(argv), directory, _parse_env(command.get("env"), where))


def _parse_live_checks(data: object) -> dict[str, LiveCheck]:
    if not isinstance(data, dict) or len(data) > 20:
        raise ValueError("live_checks must be an object with at most 20 named checks")
    checks = {}
    for name, entry in data.items():
        if not _NAME_PATTERN.fullmatch(name) or len(name) > 64:
            raise ValueError(f"live_checks name {name!r} must be at most 64 lowercase letters, numbers and hyphens")
        where = f"live_checks.{name}"
        step = _parse_step(entry, where, frozenset({"every", "timeout"}))
        every = entry.get("every")
        if every is not None:
            match = re.fullmatch(r"([1-9][0-9]{0,3})([mhd])", every) if isinstance(every, str) else None
            every = int(match[1]) * {"m": 60, "h": 3600, "d": 86400}[match[2]] if match else 0
            if not 15 * 60 <= every <= 7 * 86400:
                raise ValueError(f"{where}.every must be from 15m through 7d, for example 1h")
        timeout = entry.get("timeout", LiveCheck.timeout)
        if type(timeout) is not int or not 1 <= timeout <= 3600:
            raise ValueError(f"{where}.timeout must be 1 through 3600 seconds")
        checks[name] = LiveCheck(step, every, timeout)
    return checks


def _parse_component(entry: object, index: int) -> Component:
    where = f"components[{index}]"
    if not isinstance(entry, dict):
        raise ValueError(f"{where} must be an object")

    comp_type = entry.get("type")
    if comp_type == "static":
        allowed = _COMMON_FIELDS | _STATIC_FIELDS | _SPA_FIELDS
    elif comp_type == "godot-web":
        allowed = _COMMON_FIELDS | _STATIC_FIELDS
    elif comp_type == "service":
        allowed = _COMMON_FIELDS | _SERVICE_FIELDS
    else:
        raise ValueError(f"{where}: type must be 'static', 'godot-web' or 'service', got {comp_type!r}")

    _reject_unknown_keys(entry, allowed, where)

    name = _require_str(entry, "name", where)
    if not _NAME_PATTERN.match(name):
        raise ValueError(f"{where}: name {name!r} must match {_NAME_PATTERN.pattern}")
    where = f"component {name!r}"

    domain = _require_str(entry, "domain", where)
    if has_placeholder(domain):
        _validate_placeholders(domain, "domain", where)
    elif not validate_host(domain):
        raise ValueError(f"{where}: invalid domain: {domain}")

    path = entry.get("path", "/")
    if not isinstance(path, str) or not path.startswith("/"):
        raise ValueError(f"{where}: path must be a string starting with '/'")
    validate_no_control_characters(path, f"{where} path")
    from lib.nginx_validation import validate_nginx_path
    validate_nginx_path(path)

    build = _parse_build(entry.get("build"), where)
    env = _parse_env(entry.get("env"), where)

    common = dict(
        name=name,
        type=comp_type,
        domain=domain,
        path=path,
        build=build,
        env=env,
        artifacts=(
            _validate_artifact_paths(entry["artifacts"], comp_type, where)
            if "artifacts" in entry else None
        ),
    )

    if comp_type in ("static", "godot-web"):
        output = _require_str(entry, "output", where)
        _require_repo_relative(output, "output", where)
        if not re.fullmatch(r"[A-Za-z0-9_./-]+", output):
            raise ValueError(f"{where}: output must use safe Nginx path characters")
        spa = entry.get("spa", False)
        if type(spa) is not bool:
            raise ValueError(f"{where}: spa must be a boolean")
        return Component(output=output, spa=spa, **common)

    return _parse_service(entry, where, common)


def _parse_service(entry: dict, where: str, common: dict) -> Component:
    public_udp = _parse_public_udp(entry.get("public_udp", []), where)
    udp_names = frozenset(f"udp_{listener.port}" for listener in public_udp)
    binary = entry.get("binary")
    exec_cmd = entry.get("exec")
    if (binary is None) == (exec_cmd is None):
        raise ValueError(f"{where}: exactly one of 'binary' or 'exec' is required")
    if binary is not None:
        if not isinstance(binary, str) or not binary:
            raise ValueError(f"{where}: binary must be a non-empty string")
        _require_repo_relative(binary, "binary", where)
    if exec_cmd is not None:
        if not isinstance(exec_cmd, str) or not exec_cmd:
            raise ValueError(f"{where}: exec must be a non-empty string")
        validate_systemd_exec_command(exec_cmd, f"{where} exec")
        _validate_placeholders(exec_cmd, "exec", where, udp_names)

    raw_port = entry.get("port")
    if raw_port == "auto":
        port = None
    elif isinstance(raw_port, int) and not isinstance(raw_port, bool):
        port = raw_port
        if not MIN_PORT <= port <= MAX_PORT:
            raise ValueError(f"{where}: port must be between {MIN_PORT} and {MAX_PORT}, got {port}")
    else:
        raise ValueError(f"{where}: port must be an integer or 'auto'")

    env_file = entry.get("env_file")
    if env_file is not None:
        if not isinstance(env_file, str) or not env_file:
            raise ValueError(f"{where}: env_file must be a non-empty string")
        validate_filesystem_path(env_file, must_exist=False)
        _validate_placeholders(env_file, "env_file", where)
        # Must resolve to an absolute server-side path: either literally absolute
        # or built from placeholders (e.g. {{base_dir}}/{{name}}/.env).
        if not has_placeholder(env_file) and not os.path.isabs(env_file):
            raise ValueError(
                f"{where}: env_file must be an absolute server-side path or use "
                f"{{{{...}}}} placeholders"
            )

    runtime_binding = entry.get("runtime_binding")
    if "runtime_binding" in entry:
        from lib.runtime_bindings import validate_runtime_binding
        runtime_binding = validate_runtime_binding(runtime_binding)
        if env_file is not None:
            raise ValueError(f"{where}: runtime_binding and env_file are mutually exclusive")

    runtime_env = _parse_env(
        entry.get("runtime_env"), where, field="runtime_env", validate_templates=True,
        extra_templates=udp_names,
    )

    reverse_proxy = entry.get("reverse_proxy", True)
    if not isinstance(reverse_proxy, bool):
        raise ValueError(f"{where}: reverse_proxy must be a boolean")

    health = entry.get("health")
    if health is not None and (not isinstance(health, str) or not health.startswith("/")):
        raise ValueError(f"{where}: health must be a string starting with '/'")
    if health is not None:
        validate_no_control_characters(health, f"{where} health")

    release_check = entry.get("release_check")
    if release_check is not None:
        if not isinstance(release_check, str) or not release_check:
            raise ValueError(f"{where}: release_check must be a non-empty command")
        if health is None:
            raise ValueError(f"{where}: release_check needs health, which tells it when the service has started")
        validate_systemd_exec_command(release_check, f"{where} release_check")
        _validate_placeholders(release_check, "release_check", where, udp_names)
        from lib.manifest_serving import release_check_binary
        release_check_binary(release_check)

    working_dir = entry.get("working_dir")
    if working_dir is not None:
        if not isinstance(working_dir, str) or not working_dir:
            raise ValueError(f"{where}: working_dir must be a non-empty string")
        validate_filesystem_path(working_dir, must_exist=False)
        _validate_placeholders(working_dir, "working_dir", where)

    sqlite_backup = entry.get("sqlite_backup")
    if sqlite_backup is not None:
        if not isinstance(sqlite_backup, str) or not sqlite_backup:
            raise ValueError(f"{where}: sqlite_backup must be a non-empty string")
        validate_filesystem_path(sqlite_backup, must_exist=False)
        _validate_placeholders(sqlite_backup, "sqlite_backup", where)
        if not has_placeholder(sqlite_backup) and not os.path.isabs(sqlite_backup):
            raise ValueError(
                f"{where}: sqlite_backup must be an absolute server-side path or use "
                f"{{{{...}}}} placeholders"
            )

    backup_retention = entry.get("backup_retention", 10)
    if (
        not isinstance(backup_retention, int)
        or isinstance(backup_retention, bool)
        or not 1 <= backup_retention <= 100
    ):
        raise ValueError(f"{where}: backup_retention must be an integer from 1 through 100")

    return Component(
        binary=binary,
        exec=exec_cmd,
        port=port,
        env_file=env_file,
        runtime_binding=runtime_binding,
        runtime_env=runtime_env,
        reverse_proxy=reverse_proxy,
        health=health,
        working_dir=working_dir,
        sqlite_backup=sqlite_backup,
        backup_retention=backup_retention,
        public_udp=public_udp,
        release_check=release_check,
        **common,
    )


def _parse_public_udp(value: object, where: str) -> list[PublicUDP]:
    if not isinstance(value, list) or len(value) > 32:
        raise ValueError(f"{where}: public_udp must be an array with at most 32 listeners")
    listeners: list[PublicUDP] = []
    seen: set[int] = set()
    for entry in value:
        if not isinstance(entry, dict):
            raise ValueError(f"{where}: public_udp listeners must be objects")
        _reject_unknown_keys(entry, {"port", "hostname"}, where + " public_udp")
        port = validate_network_port(entry.get("port"), where + " UDP port", minimum=MIN_PORT)
        hostname = entry.get("hostname")
        if hostname is not None and (not isinstance(hostname, str) or not validate_host(hostname)):
            raise ValueError(f"{where}: invalid public_udp hostname")
        if port in seen:
            raise ValueError(f"{where}: duplicate public_udp port {port}")
        seen.add(port)
        listeners.append(PublicUDP(port, hostname))
    return listeners


def _parse_build(value: object, where: str) -> StrList:
    if value is None:
        return []
    if isinstance(value, str):
        if not value.strip():
            raise ValueError(f"{where}: build command must be non-empty")
        return [value]
    if isinstance(value, list):
        commands: StrList = []
        for command in value:
            if not isinstance(command, str) or not command.strip():
                raise ValueError(f"{where}: each build command must be a non-empty string")
            commands.append(command)
        if not commands:
            raise ValueError(f"{where}: build array must not be empty")
        return commands
    raise ValueError(f"{where}: build must be a string or array of strings")


def _parse_env(
    value: object,
    where: str,
    *,
    field: str = "env",
    validate_templates: bool = False,
    extra_templates: frozenset[str] = frozenset(),
) -> StrDict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{where}: {field} must be an object of string values")
    env: StrDict = {}
    for key, val in value.items():
        validate_environment_variable_name(key, name=f"{where} {field} variable")
        if not isinstance(val, str):
            raise ValueError(f"{where}: {field} value for {key!r} must be a string")
        if validate_templates:
            validate_no_control_characters(val, f"{where} {field} value for {key!r}")
            _validate_placeholders(val, field, where, extra_templates)
        env[key] = val
    return env


def _require_str(entry: dict, key: str, where: str) -> str:
    value = entry.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"{where}: {key} is required and must be a non-empty string")
    validate_no_control_characters(value, f"{where} {key}")
    return value


def _require_repo_relative(value: str, key: str, where: str) -> None:
    """Reject absolute paths and any that escape the repo root via '..'."""
    validate_filesystem_path(value, must_exist=False)
    if os.path.isabs(value):
        raise ValueError(f"{where}: {key} must be relative to the repo root: {value}")
    normalized = os.path.normpath(value)
    if normalized == ".." or normalized.startswith(".." + os.sep):
        raise ValueError(f"{where}: {key} must not escape the repo root: {value}")


def _validate_artifact_paths(value: object, component_type: str, where: str) -> StrList:
    """Validate canonical, repository-relative paths used for prebuilt payloads."""
    if not isinstance(value, list) or not 1 <= len(value) <= 128:
        raise ValueError(f"{where}: artifacts must be an array containing 1–128 paths")

    paths: StrList = []
    seen: set[str] = set()
    for path in value:
        if not isinstance(path, str) or not path or len(path) > 4096:
            raise ValueError(
                f"{where}: artifact paths must be non-empty strings of at most 4096 characters"
            )
        # Keep the shared path/control checks here, but do not resolve or inspect
        # any path on disk: declarations are lexical packaging metadata.
        validate_filesystem_path(path, must_exist=False)
        validate_no_control_characters(path, f"{where} artifact path")

        if path == ".":
            if component_type not in {"static", "godot-web"}:
                raise ValueError(f"{where}: '.' is allowed only for whole-root static artifacts")
        else:
            if os.path.isabs(path) or path.startswith("/"):
                raise ValueError(f"{where}: artifact paths must be repository-relative: {path}")
            if "\\" in path or ":" in path:
                raise ValueError(f"{where}: artifact paths must use canonical slash paths: {path}")
            segments = path.split("/")
            if any(segment in {"", ".", ".."} for segment in segments):
                raise ValueError(f"{where}: artifact paths must not contain empty, '.' or '..' segments: {path}")

        validate_artifact_path(path, allow_root=True)

        if path in seen:
            raise ValueError(f"{where}: duplicate artifact path: {path!r}")
        seen.add(path)
        paths.append(path)

    if "." in seen and len(paths) > 1:
        raise ValueError(f"{where}: '.' must be the only artifact path for whole-root selection")
    return paths


def _reject_unknown_keys(data: dict, allowed: set[str], where: str) -> None:
    unknown = set(data) - allowed
    if unknown:
        raise ValueError(f"{where}: unknown field(s): {', '.join(sorted(unknown))}")
