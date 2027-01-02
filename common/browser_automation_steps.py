"""Provision isolated Playwright browser automation for coding agents."""

from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shlex
import stat
import tempfile
from urllib.parse import quote

from lib.agent.probe import run_probe
from lib.atomic_io import DEFAULT_JSON_MAX_BYTES, read_json_file, rename_path_durable, write_json_atomic, write_text_atomic
from lib.command_results import command_error
from lib.config import SetupConfig
from lib.maintenance_defaults import DEFAULT_SETUP_TMPDIR
from lib.opencode_config import parse_opencode_config, register_opencode_browser
from lib.remote_utils import get_user_home, is_dry_run, missing_packages, run
from lib.service_node import (
    SERVICE_NODE, SERVICE_NPM_CLI, _root_owned_path, install_service_node, node_environment, verify_service_node,
)
from lib.types import JSONDict

from .agent_steps import (
    _chown_user_directory_chain,
    _ensure_agent_directory,
    _reject_symlinked_agent_destination,
    _tool_available,
    _tool_path,
    reconcile_agent_workflow_skills,
)
from .common_steps import _run_as_login_user


PLAYWRIGHT_MCP_SERVER_NAME = "basaltwater-playwright"
STABLE_PLAYWRIGHT_VERSION = re.compile(r"[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}")
_MCP_DEPENDENCY_VERSION = re.compile(STABLE_PLAYWRIGHT_VERSION.pattern + r"(?:-[0-9A-Za-z.-]{1,75})?")
_NPM_INTEGRITY = re.compile(r"sha512-[A-Za-z0-9+/]{86}==")
_NPM_REGISTRY = "--registry=https://registry.npmjs.org"

PLAYWRIGHT_ROOT = "/opt/basaltwater-playwright"
PLAYWRIGHT_STABLE_ROOT = "/opt/basaltwater-playwright-stable"
PLAYWRIGHT_MODULE = os.path.join(
    PLAYWRIGHT_ROOT,
    "current",
    "node_modules",
    "playwright",
)
PLAYWRIGHT_SMOKE_SCRIPT = os.path.join(PLAYWRIGHT_ROOT, "browser-smoke.js")
PLAYWRIGHT_MCP_CONFIG = os.path.join(PLAYWRIGHT_ROOT, "mcp-config.json")
PLAYWRIGHT_MCP_WRAPPER = "/usr/local/bin/basaltwater-playwright-mcp"
PLAYWRIGHT_DOCTOR_WRAPPER = "/usr/local/bin/basaltwater-playwright-doctor"
SYSTEM_NODE = SERVICE_NODE
SYSTEM_TIMEOUT = "/usr/bin/timeout"
PLAYWRIGHT_SMOKE_ACTION_TIMEOUT_MS = 120_000
PLAYWRIGHT_SMOKE_PROCESS_TIMEOUT_SECONDS = 180
PLAYWRIGHT_MCP_OUTPUT_MAX_BYTES = 256 * 1024 * 1024
PLAYWRIGHT_MCP_SETTLE_TIMEOUT_MS = 1_000

_BROWSER_EXECUTABLE_SCRIPT = (
    "const engine = require(process.argv[1])[process.argv[2]]; "
    "process.stdout.write(engine.executablePath());"
)
_BROWSER_TMPDIR_EXPORT = f'export TMPDIR="${{TMPDIR:-{DEFAULT_SETUP_TMPDIR}}}"'


_MCP_WRAPPER_CONTENT = (
    "#!/bin/sh\n"
    "set -eu\n"
    "umask 077\n"
    "unset NODE_OPTIONS NODE_PATH\n"
    f"{_BROWSER_TMPDIR_EXPORT}\n"
    'export PLAYWRIGHT_BROWSERS_PATH="$HOME/.cache/ms-playwright"\n'
    'export PLAYWRIGHT_SKIP_BROWSER_GC=1\n'
    'engine="chromium"\n'
    'if [ "${1-}" = "--engine" ]; then\n'
    '  engine="${2-}"\n'
    '  [ "$#" -ge 2 ] || exit 2\n'
    '  shift 2\n'
    'fi\n'
    'case "$engine" in\n'
    'chromium)\n'
    f'config_path="{PLAYWRIGHT_MCP_CONFIG}"\n'
    'output_dir="$HOME/.local/state/basaltwater/playwright-mcp"\n'
    ';;\n'
    'firefox)\n'
    f'config_path="{PLAYWRIGHT_ROOT}/mcp-firefox-config.json"\n'
    'output_dir="$HOME/.local/state/basaltwater/playwright-mcp/firefox"\n'
    ';;\n'
    '*) echo "Unsupported managed browser engine: $engine" >&2; exit 2;;\n'
    'esac\n'
    f'if ! release="$(/usr/bin/readlink -f "{PLAYWRIGHT_ROOT}/current")" || [ ! -d "$release" ]; then\n'
    '  echo "Managed Playwright runtime is missing. Rerun Basaltwater setup." >&2\n'
    '  exit 1\n'
    'fi\n'
    f'browser_path="$({SYSTEM_NODE} -e {shlex.quote(_BROWSER_EXECUTABLE_SCRIPT)} '
    '"$release/node_modules/playwright" "$engine")"\n'
    'if [ ! -f "$browser_path" ] || [ ! -x "$browser_path" ]; then\n'
    '  echo "Managed Playwright $engine is not executable: $browser_path" >&2\n'
    "  exit 1\n"
    "fi\n"
    'mkdir -p "$output_dir"\n'
    'chmod 0700 "$output_dir"\n'
    f'exec {SYSTEM_NODE} "$release/node_modules/@playwright/mcp/cli.js" --headless --isolated \\\n'
    '  --browser "$engine" --config "$config_path" \\\n'
    '  --executable-path "$browser_path" \\\n'
    "  --caps vision \\\n"
    '  --output-dir "$output_dir" \\\n'
    f"  --timeout-settle {PLAYWRIGHT_MCP_SETTLE_TIMEOUT_MS} \\\n"
    f'  --output-max-size {PLAYWRIGHT_MCP_OUTPUT_MAX_BYTES} "$@"\n'
)

_DOCTOR_WRAPPER_CONTENT = (
    "#!/bin/sh\n"
    "set -eu\n"
    "unset NODE_OPTIONS NODE_PATH\n"
    f"{_BROWSER_TMPDIR_EXPORT}\n"
    'export PLAYWRIGHT_BROWSERS_PATH="$HOME/.cache/ms-playwright"\n'
    f"exec {SYSTEM_TIMEOUT} --signal=TERM --kill-after=10s "
    f"{PLAYWRIGHT_SMOKE_PROCESS_TIMEOUT_SECONDS}s "
    f"{SYSTEM_NODE} {PLAYWRIGHT_SMOKE_SCRIPT}\n"
)

_SMOKE_SCRIPT_CONTENT = f"""'use strict';

const engine = process.argv.includes('firefox') ? 'firefox' : 'chromium';
const browserType = require('{PLAYWRIGHT_MODULE}')[engine];

(async () => {{
  const executablePath = browserType.executablePath();
  const browser = await browserType.launch({{
    executablePath,
    headless: true,
    args: engine === 'chromium' ? ['--disable-features=NativeNotifications'] : [],
    timeout: {PLAYWRIGHT_SMOKE_ACTION_TIMEOUT_MS},
  }});
  try {{
    const page = await browser.newPage({{
      viewport: {{ width: 640, height: 480 }},
    }});
    page.setDefaultTimeout({PLAYWRIGHT_SMOKE_ACTION_TIMEOUT_MS});
    page.setDefaultNavigationTimeout({PLAYWRIGHT_SMOKE_ACTION_TIMEOUT_MS});
    await page.setContent(`
      <button id="verify" onclick="this.textContent='browser-ready'">verify</button>
    `);
    await page.locator('#verify').click();
    const text = await page.locator('#verify').textContent();
    const screenshot = await page.screenshot();
    if (text !== 'browser-ready' || screenshot.length < 100) {{
      throw new Error('browser interaction or rendering verification failed');
    }}
    process.stdout.write('browser-ready\\n');
  }} finally {{
    await browser.close();
  }}
}})().catch((error) => {{
  process.stderr.write(`${{error.stack || error}}\\n`);
  process.exitCode = 1;
}});
"""


def _opencode_config_path(config_dir: str) -> str:
    """OpenCode loads global JSONC after JSON, so update the final layer."""
    json_path = os.path.join(config_dir, "opencode.json")
    jsonc_path = os.path.join(config_dir, "opencode.jsonc")
    if os.path.lexists(jsonc_path):
        return jsonc_path
    return json_path


def _load_opencode_config(path: str) -> JSONDict:
    """Load JSON or JSONC OpenCode configuration into a JSON object."""
    # Setup may run as root against a user-controlled destination. Do not
    # follow a substituted link or block opening a FIFO before checking it.
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as file_obj:
        file_stat = os.fstat(file_obj.fileno())
        if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_nlink != 1:
            raise ValueError(f"OpenCode config must be a singly linked regular file: {path}")
        content = file_obj.read(DEFAULT_JSON_MAX_BYTES + 1)
        if len(content) > DEFAULT_JSON_MAX_BYTES:
            raise ValueError("OpenCode config exceeds the size limit")
    return parse_opencode_config(content.decode("utf-8"))


def _ensure_safe_root_path(path: str) -> None:
    """Reject a symlinked root-owned install path before mutation."""
    absolute_path = os.path.abspath(path)
    current = os.path.sep
    for component in absolute_path.split(os.path.sep):
        if not component:
            continue
        current = os.path.join(current, component)
        if os.path.lexists(current) and os.path.islink(current):
            raise RuntimeError(f"Refusing symlinked browser automation path: {current}")


def _npm_metadata(name: str, selector: str) -> dict:
    url = f"https://registry.npmjs.org/{quote(name, safe='')}/{selector}"
    result = run_probe(["/usr/bin/curl", "-q", "-fsS", "--proto", "=https", url],
                       timeout=30, max_bytes=128 * 1024, env=node_environment())
    if result.issue:
        raise RuntimeError(f"Could not resolve Playwright package {name}@{selector}: {result.issue}")
    value = json.loads(result.output)
    if not isinstance(value, dict) or value.get("name") != name:
        raise RuntimeError(f"Unexpected npm release metadata for {name}")
    return value


def _package_versions(package: dict, *, stable: bool) -> tuple[str, str]:
    version = package.get("version")
    dependencies = package.get("dependencies")
    dependency = dependencies.get("playwright") if isinstance(dependencies, dict) else None
    expected = {"playwright": version} if stable else {"playwright": dependency, "playwright-core": dependency}
    if (not isinstance(version, str) or not STABLE_PLAYWRIGHT_VERSION.fullmatch(version)
            or not isinstance(dependency, str) or not _MCP_DEPENDENCY_VERSION.fullmatch(dependency)
            or dependencies != expected):
        raise RuntimeError("Playwright release must declare the expected exact runtime dependencies")
    return version, dependency


_NPM_METADATA_CACHE: ContextVar[dict[tuple[str, str], dict] | None] = ContextVar(
    "_NPM_METADATA_CACHE",
    default=None,
)


@contextmanager
def _npm_metadata_cache() -> Iterator[None]:
    """Share immutable npm version metadata across sibling runtime channels."""
    token = _NPM_METADATA_CACHE.set({})
    try:
        yield
    finally:
        _NPM_METADATA_CACHE.reset(token)


def _cached_npm_metadata(name: str, selector: str) -> dict:
    cache = _NPM_METADATA_CACHE.get()
    key = (name, selector)
    if cache is not None and key in cache:
        return cache[key]
    value = _npm_metadata(name, selector)
    if cache is not None and selector != "latest":
        cache[key] = value
    return value


def _resolve_playwright_release(*, stable: bool) -> dict[str, tuple[str, str]]:
    name = "@playwright/test" if stable else "@playwright/mcp"
    package = _cached_npm_metadata(name, "latest")
    package_version, dependency = _package_versions(package, stable=stable)
    cache = _NPM_METADATA_CACHE.get()
    deps_needed = [
        dep for dep in ("playwright", "playwright-core")
        if cache is None or (dep, dependency) not in cache
    ]
    if len(deps_needed) > 1:
        with ThreadPoolExecutor(max_workers=2) as executor:
            fetched = dict(zip(
                deps_needed,
                executor.map(lambda dep: _npm_metadata(dep, dependency), deps_needed),
            ))
        if cache is not None:
            for dep, metadata in fetched.items():
                cache[(dep, dependency)] = metadata
    else:
        fetched = {dep: _cached_npm_metadata(dep, dependency) for dep in ("playwright", "playwright-core")}
    packages = (
        (name, package_version, package),
        ("playwright", dependency, fetched.get("playwright") or _cached_npm_metadata("playwright", dependency)),
        ("playwright-core", dependency, fetched.get("playwright-core") or _cached_npm_metadata("playwright-core", dependency)),
    )
    expected = {}
    for pkg_name, version, metadata in packages:
        dist = metadata.get("dist")
        integrity = dist.get("integrity") if isinstance(dist, dict) else None
        if (metadata.get("version") != version or not isinstance(integrity, str)
                or not _NPM_INTEGRITY.fullmatch(integrity)):
            raise RuntimeError(f"Missing publisher integrity for {pkg_name}@{version}")
        expected[pkg_name] = (version, integrity)
    return expected


def managed_playwright_root(root: str) -> Path:
    """Resolve the activated release, including the earlier flat layout."""
    prefix = Path(root)
    current = prefix / "current"
    if not current.is_symlink():
        if current.exists():
            raise RuntimeError(f"Invalid managed Playwright release link: {current}")
        return prefix
    target = Path(os.readlink(current))
    if (len(target.parts) != 2 or target.parts[0] != "releases"
            or not STABLE_PLAYWRIGHT_VERSION.fullmatch(target.name)):
        raise RuntimeError(f"Invalid managed Playwright release link: {current}")
    release = prefix / target
    _ensure_safe_root_path(str(release))
    return release


def verify_playwright_release(root: Path, *, stable: bool,
                              expected: dict[str, tuple[str, str]] | None = None) -> str:
    """Verify installed versions and package-lock integrity before executing code."""
    name = "@playwright/test" if stable else "@playwright/mcp"
    modules = root / "node_modules"
    package = read_json_file(str(modules / name / "package.json"), max_bytes=64 * 1024)
    if not isinstance(package, dict) or package.get("name") != name:
        raise RuntimeError(f"Missing managed Playwright package {name}")
    package_version, dependency = _package_versions(package, stable=stable)
    lock = read_json_file(str(root / "package-lock.json"), max_bytes=256 * 1024)
    entries = lock.get("packages") if isinstance(lock, dict) else None
    if not isinstance(entries, dict):
        raise RuntimeError("Installed Playwright package lock has no package inventory")
    for name, version in ((name, package_version), ("playwright", dependency), ("playwright-core", dependency)):
        entry = entries.get(f"node_modules/{name}")
        metadata = read_json_file(str(modules / name / "package.json"), max_bytes=64 * 1024)
        integrity = entry.get("integrity") if isinstance(entry, dict) else None
        if (not isinstance(metadata, dict) or metadata.get("name") != name or metadata.get("version") != version
                or not isinstance(integrity, str) or not _NPM_INTEGRITY.fullmatch(integrity)
                or entry.get("version") != version or (expected is not None and expected[name] != (version, integrity))):
            raise RuntimeError(f"Installed Playwright package failed integrity verification: {name}")
    return dependency


def _install_runtime_package(config: SetupConfig, *, stable: bool = False) -> None:
    """Stage matched npm packages and browser payloads before changing the live release."""
    root = Path(PLAYWRIGHT_STABLE_ROOT if stable else PLAYWRIGHT_ROOT)
    _ensure_safe_root_path(str(root / "releases"))
    verify_service_node()
    run(["install", "-d", "-m", "0755", "-o", "root", "-g", "root", str(root / "releases")])
    _root_owned_path(root / "releases", directory=True)
    current = managed_playwright_root(str(root))
    expected = _resolve_playwright_release(stable=stable)
    package_name = "@playwright/test" if stable else "@playwright/mcp"
    version = expected[package_name][0]
    destination = root / "releases" / version
    if current != root and tuple(map(int, current.name.split("."))) > tuple(map(int, version.split("."))):
        raise RuntimeError(f"Refusing to downgrade installed {package_name} to {version}")
    with tempfile.TemporaryDirectory(prefix=".playwright-stage-", dir=root) as temporary:
        work = Path(temporary)
        target = destination
        if not destination.exists():
            target = work / "package"
            target.mkdir(mode=0o755)
            environment = node_environment()
            for kind in ("user", "global"):
                config_path = work / f"{kind}.npmrc"
                write_text_atomic(str(config_path), "", mode=0o600)
                environment[f"NPM_CONFIG_{kind.upper()}CONFIG"] = str(config_path)
            run([SYSTEM_NODE, SERVICE_NPM_CLI, "install", "--ignore-scripts", "--no-audit", "--no-fund",
                 "--save-exact", "--prefix", str(target), _NPM_REGISTRY, f"{package_name}@{version}"],
                env=environment, cwd=temporary)
            run(["chmod", "-R", "u=rwX,go=rX", str(target)])
        else:
            _root_owned_path(destination, directory=True)
        dependency = verify_playwright_release(target, stable=stable, expected=expected)
        if target != destination:
            if not stable:
                cli = target / "node_modules/@playwright/mcp/cli.js"
                run([SYSTEM_NODE, str(cli), "--headless", "--isolated", "--caps", "vision",
                     "--timeout-settle", str(PLAYWRIGHT_MCP_SETTLE_TIMEOUT_MS),
                     "--output-max-size", str(PLAYWRIGHT_MCP_OUTPUT_MAX_BYTES), "--version"],
                    env=node_environment(), timeout=30, capture_output=True)
            # Playwright registers the absolute playwright-core directory in
            # the user's cache. A staging path disappears after activation.
            rename_path_durable(str(target), str(destination))
        try:
            _install_browser(config, root=destination, version=dependency)
            if current != destination:
                _run_smoke_test(config, candidate=destination)
                if _existing_firefox_payload(config, current):
                    _install_browser(config, root=destination, version=dependency, engine="firefox")
                    _run_smoke_test(config, candidate=destination, engine="firefox")
        except Exception:
            if target != destination:
                rename_path_durable(str(destination), str(target))
            raise
        if current != destination:
            link = work / "current"
            link.symlink_to(destination.relative_to(root))
            rename_path_durable(str(link), str(root / "current"))


def _write_if_changed(path: str, content: str, *, mode: int) -> None:
    if os.path.isfile(path) and not os.path.islink(path):
        try:
            if stat.S_IMODE(os.stat(path).st_mode) == mode:
                with open(path, "r", encoding="utf-8") as existing:
                    if existing.read() == content:
                        return
        except OSError:
            pass
    write_text_atomic(path, content, mode=mode)


def _write_launchers() -> None:
    """Install fixed headless launchers and the local browser smoke test."""
    firefox_config = os.path.join(os.path.dirname(PLAYWRIGHT_MCP_CONFIG), "mcp-firefox-config.json")
    for path in (
        PLAYWRIGHT_MCP_WRAPPER,
        PLAYWRIGHT_DOCTOR_WRAPPER,
        PLAYWRIGHT_SMOKE_SCRIPT,
        PLAYWRIGHT_MCP_CONFIG,
        firefox_config,
    ):
        _ensure_safe_root_path(path)

    # Publish the config before a newly launched MCP process can reference it.
    mcp_config_text = json.dumps(
        {"browser": {"launchOptions": {"args": ["--disable-features=NativeNotifications"]}}},
        indent=2, allow_nan=False,
    ) + "\n"
    firefox_config_text = json.dumps(
        {"browser": {"browserName": "firefox"}},
        indent=2, allow_nan=False,
    ) + "\n"
    _write_if_changed(PLAYWRIGHT_MCP_CONFIG, mcp_config_text, mode=0o644)
    _write_if_changed(firefox_config, firefox_config_text, mode=0o644)
    _write_if_changed(PLAYWRIGHT_MCP_WRAPPER, _MCP_WRAPPER_CONTENT, mode=0o755)
    _write_if_changed(PLAYWRIGHT_DOCTOR_WRAPPER, _DOCTOR_WRAPPER_CONTENT, mode=0o755)
    _write_if_changed(PLAYWRIGHT_SMOKE_SCRIPT, _SMOKE_SCRIPT_CONTENT, mode=0o644)


def reconcile_existing_browser_automation(config: SetupConfig) -> None:
    """Refresh an existing managed installation without changing agent registrations."""
    if config.browser_automation or config.disable_browser_automation:
        return
    if is_dry_run():
        print(
            "  [DRY-RUN] Would refresh service Node and managed Playwright releases "
            "when installed"
        )
        return

    mcp = managed_playwright_root(PLAYWRIGHT_ROOT)
    required_paths = (mcp / "node_modules/@playwright/mcp/cli.js",
                      PLAYWRIGHT_MCP_WRAPPER, PLAYWRIGHT_DOCTOR_WRAPPER, PLAYWRIGHT_SMOKE_SCRIPT)
    if not all(os.path.isfile(path) for path in required_paths):
        print("  ✓ No complete existing Playwright browser installation to reconcile")
        return

    install_service_node()
    with _npm_metadata_cache():
        _install_runtime_package(config)
        _install_runtime_package(config, stable=True)
    _write_launchers()
    print("  ✓ Existing Playwright browser installation refreshed")


def _browser_executable_command(root: Path, engine: str) -> str:
    module = shlex.quote(str(root / "node_modules/playwright"))
    return f"{SYSTEM_NODE} -e {shlex.quote(_BROWSER_EXECUTABLE_SCRIPT)} {module} {engine}"


def _existing_firefox_payload(config: SetupConfig, root: Path) -> bool:
    if not (root / "node_modules/playwright/package.json").is_file():
        return False
    executable = _browser_executable_command(root, "firefox")
    result = _run_as_login_user(
        config.username, get_user_home(config.username),
        'export PLAYWRIGHT_BROWSERS_PATH="$HOME/.cache/ms-playwright" && unset NODE_OPTIONS NODE_PATH && '
        f'browser_path="$({executable})" && test -f "$browser_path" && test -x "$browser_path"',
        check=False,
        login_shell=False,
    )
    return result.returncode == 0


def _install_browser(config: SetupConfig, *, root: Path, version: str, engine: str = "chromium") -> bool:
    """Install the user-owned payload and the standard Chromium dependencies."""
    user_home = get_user_home(config.username)
    cli = os.path.join(root, "node_modules/playwright/cli.js")
    executable_command = _browser_executable_command(root, engine)
    deps_marker = f"/var/lib/basaltwater/state/playwright-deps-{version}"
    deps_changed = engine == "chromium" and (config.refresh_packages or not os.path.exists(deps_marker))
    if deps_changed:
        run(f"{SYSTEM_NODE} {shlex.quote(cli)} install-deps chromium", env=node_environment())
        os.makedirs(os.path.dirname(deps_marker), mode=0o755, exist_ok=True)
        with open(deps_marker, "w", encoding="utf-8") as marker:
            marker.write("basaltwater Playwright OS dependencies installed\n")
        os.chmod(deps_marker, 0o644)
    elif engine == "chromium":
        print("  ✓ Playwright OS dependencies already installed; skipping apt transaction")

    browser_marker = (
        f"$HOME/.cache/ms-playwright/.basaltwater-{engine}-"
        f"{version}.installed"
    )
    # Playwright uses the package path's SHA-1 as a lookup key, not a trust check.
    core = str(root / "node_modules/playwright-core")
    key = hashlib.sha1(core.encode(), usedforsecurity=False).hexdigest()
    registration = f'"$PLAYWRIGHT_BROWSERS_PATH/.links/{key}"'
    registered = (
        f'test -f {registration} && test ! -L {registration} && '
        f'printf %s {shlex.quote(core)} | /usr/bin/cmp -s - {registration}'
    )
    browser_ready = not config.refresh_packages and _run_as_login_user(
        config.username,
        user_home,
        'export PLAYWRIGHT_BROWSERS_PATH="$HOME/.cache/ms-playwright" && '
        'export PLAYWRIGHT_SKIP_BROWSER_GC=1 && unset NODE_OPTIONS NODE_PATH && '
        f'test -f "{browser_marker}" && '
        f'{registered} && '
        f'browser_path="$({executable_command})" && '
        'test -f "$browser_path" && '
        'test -x "$browser_path"',
        check=False,
        login_shell=False,
    ).returncode == 0
    if browser_ready:
        print(f"  ✓ Playwright {engine} already installed; skipping browser download")
        return deps_changed

    _run_as_login_user(
        config.username,
        user_home,
        f"{_BROWSER_TMPDIR_EXPORT} && "
        'export PLAYWRIGHT_BROWSERS_PATH="$HOME/.cache/ms-playwright" && '
        'export PLAYWRIGHT_SKIP_BROWSER_GC=1 && unset NODE_OPTIONS NODE_PATH && '
        f"{SYSTEM_NODE} {shlex.quote(cli)} install {engine} && "
        f'{registered} && '
        f'browser_path="$({executable_command})" && '
        'test -f "$browser_path" && '
        'test -x "$browser_path" && '
        f"mkdir -p \"$HOME/.cache/ms-playwright\" && "
        f"printf '%s\\n' {shlex.quote(version)} > \"{browser_marker}\"",
        login_shell=False,
    )
    return True


def _configure_codex(config: SetupConfig) -> None:
    """Register the managed Playwright MCP launcher through the Codex CLI."""
    executable = _tool_path(config, "codex")
    if not executable:
        raise RuntimeError("Codex was selected but is not available for MCP registration")
    user_home = get_user_home(config.username)
    # Codex replaces a same-name entry. Removing it first loses a working
    # registration if the new command fails.
    command = shlex.join([executable, "mcp", "add", PLAYWRIGHT_MCP_SERVER_NAME, "--", PLAYWRIGHT_MCP_WRAPPER])
    result = _run_as_login_user(
        config.username,
        user_home,
        f"CODEX_HOME={shlex.quote(os.path.join(user_home, '.codex'))} {command}",
        check=False,
        capture_output=True,
        timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError("Codex could not update MCP configuration. Check the target user's ~/.codex/config.toml.")


def _configure_opencode(config: SetupConfig) -> None:
    """Merge the managed local MCP server into stable OpenCode configuration."""
    if not _tool_available(config, "opencode"):
        raise RuntimeError("OpenCode was selected but is not available for MCP registration")
    user_home = get_user_home(config.username)
    config_dir = os.path.join(user_home, ".config", "opencode")
    _ensure_agent_directory(config_dir)
    _reject_symlinked_agent_destination(config_dir)
    config_path = _opencode_config_path(config_dir)

    value: JSONDict = {}
    if os.path.lexists(config_path):
        try:
            value = _load_opencode_config(config_path)
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"Cannot update malformed OpenCode config: {config_path}") from exc

    try:
        changed = register_opencode_browser(value, PLAYWRIGHT_MCP_SERVER_NAME, [PLAYWRIGHT_MCP_WRAPPER])
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc
    if changed:
        account = pwd.getpwnam(config.username)
        _chown_user_directory_chain(config, user_home, config_dir)
        write_json_atomic(config_path, value, mode=0o600, sort_keys=True, max_bytes=DEFAULT_JSON_MAX_BYTES,
                          uid=account.pw_uid, gid=account.pw_gid)


def _run_smoke_test(config: SetupConfig, *, candidate: Path | None = None, engine: str = "chromium") -> None:
    """Verify browser startup, DOM interaction, rendering, and clean shutdown."""
    command = PLAYWRIGHT_DOCTOR_WRAPPER
    if candidate is not None:
        script = _SMOKE_SCRIPT_CONTENT.replace(PLAYWRIGHT_MODULE, str(candidate / "node_modules/playwright"))
        command = (f'{_BROWSER_TMPDIR_EXPORT} && export PLAYWRIGHT_BROWSERS_PATH="$HOME/.cache/ms-playwright" && '
                   'unset NODE_OPTIONS NODE_PATH && '
                   f'{SYSTEM_TIMEOUT} --signal=TERM --kill-after=10s {PLAYWRIGHT_SMOKE_PROCESS_TIMEOUT_SECONDS}s '
                   f'{SYSTEM_NODE} -e {shlex.quote(script)} {engine}')
    result = _run_as_login_user(
        config.username,
        get_user_home(config.username),
        command,
        check=False,
        capture_output=True,
        login_shell=False,
    )
    if result.returncode == 124:
        raise RuntimeError(
            "Playwright browser smoke test timed out after "
            f"{PLAYWRIGHT_SMOKE_PROCESS_TIMEOUT_SECONDS} seconds; the target may "
            "be under memory, swap, or storage pressure"
        )
    if result.returncode != 0:
        detail = command_error(result, "browser check failed")
        raise RuntimeError(f"Playwright browser smoke test failed: {detail}")
    if result.stdout.strip() != "browser-ready":
        raise RuntimeError("Playwright browser smoke test did not return browser-ready")
    print("  Playwright browser smoke test passed")


def install_browser_automation(config: SetupConfig) -> None:
    """Install Playwright and register it for each selected compatible agent."""
    if config.browser_automation != "playwright":
        raise RuntimeError(f"Unsupported browser automation provider: {config.browser_automation}")
    if is_dry_run():
        print("  [DRY-RUN] Would install verified service Node, stable Playwright tests, MCP and Chromium")
        print("  [DRY-RUN] Would register browser automation for selected agents")
        return

    missing = missing_packages(("ca-certificates", "libstdc++6", "libatomic1"))
    if missing:
        run(
            "apt-get -o DPkg::Lock::Timeout=60 install -y -qq "
            + " ".join(shlex.quote(pkg) for pkg in missing)
        )
    install_service_node()
    with _npm_metadata_cache():
        _install_runtime_package(config)
        _install_runtime_package(config, stable=True)
    _write_launchers()
    reconcile_agent_workflow_skills(config)

    selected_tools = set(config.selected_agent_tools())
    if "codex" in selected_tools:
        _configure_codex(config)
    if "opencode" in selected_tools:
        _configure_opencode(config)
    _run_smoke_test(config)
