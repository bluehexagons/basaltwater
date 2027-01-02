"""Agent VM setup steps for explicit tools and target-side repositories."""

from __future__ import annotations

import json
import os
import platform
import pwd
import re
import shlex
import shutil
import stat
import sys
import tempfile
from pathlib import Path

from lib import user_paths
from lib.agent.credentials import (
    MAX_AGENT_CREDENTIAL_BYTES,
    codex_auth_warning,
    inspect_codex_auth_file,
)
from lib.agent.skill_bundles import (
    ANTIGRAVITY_CATALOG,
    BASE_AGENT_SKILL_NAMES,
    BROWSER_AGENT_SKILL_NAMES,
    SKILL_AGENT_TOOLS,
    _source_bundle,
    ensure_skill_directory,
    install_skill_bundle,
    legacy_antigravity_manifest,
    remove_skill_bundle,
    skill_catalogs,
)
from lib.antigravity import (
    DISABLE_AUTO_UPDATE,
    T3_MINIMUM_VERSION as ANTIGRAVITY_T3_MINIMUM_VERSION,
    T3_RECOMMENDED_VERSION as ANTIGRAVITY_T3_RECOMMENDED_VERSION,
    parse_version as parse_antigravity_version,
    version_tuple as antigravity_version_tuple,
)
from lib.command_results import command_error
from lib.config import SetupConfig
from lib.github_api import github_git_url
from lib.github_clone import github_clone_command
from lib.maintenance_defaults import APT_LOCK_OPTIONS, APT_UPDATE_OPTIONS
from lib.maintenance_systemd import configure_maintenance_timer
from lib.orchestrator_bootstrap import LAUNCHER_NAME
from lib.remote_utils import get_user_home, install_package, install_with_verify, is_dry_run, missing_packages, run
from lib.setup_directories import directory_fd
from lib.task_utils import check_path_on_smb_mount
from lib.types import StrList
from lib.validation import (
    validate_filesystem_path,
    validate_git_author_email,
    validate_git_author_name,
)
from lib.validators import validate_github_login, validate_username

from .common_steps import _ensure_user_tool_shell_environment, _run_as_login_user


REMOTE_AGENT_PAYLOAD_DIR = "/opt/basaltwater/agent_payload"
AGENT_CLI_SOURCE = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "basaltwater.py")
)
AGENT_SKILLS_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "agent_skills"))
_AGENT_CLI_MARKER = "# Managed by basaltwater agent setup"
_FRESH_AGENT_TOOLS_ATTRIBUTE = "_freshly_installed_agent_tools"
_GIT_IDENTITY_PAYLOAD_PATH = os.path.join("config", "git", "identity.json")
_MAX_GIT_IDENTITY_PAYLOAD_BYTES = 16 * 1024
_T3_GITHUB_CLI_MINIMUM = "2.81.0"


def _chown_path(config: SetupConfig, path: str) -> None:
    try:
        account = pwd.getpwnam(config.username)
    except KeyError as exc:
        raise RuntimeError(f"Target user does not exist: {config.username}") from exc

    result = run(
        ["chown", "-R", f"{account.pw_uid}:{account.pw_gid}", path],
        capture_output=True,
    )
    if result.returncode != 0:
        detail = command_error(result, "ownership change failed")
        raise RuntimeError(f"Could not set ownership for {path}: {detail}")


def _chown_user_directory_chain(
    config: SetupConfig,
    user_home: str,
    path: str,
) -> None:
    """Make every directory from ``user_home`` to ``path`` user-traversable.

    Payload setup runs as root and may create a private directory hierarchy
    before copying a single credential file. Chown only the directory entries,
    not unrelated contents in an existing user configuration tree.
    """

    try:
        account = pwd.getpwnam(config.username)
    except KeyError as exc:
        raise RuntimeError(f"Target user does not exist: {config.username}") from exc

    absolute_home = os.path.abspath(user_home)
    absolute_path = os.path.abspath(path)
    try:
        inside_home = os.path.commonpath((absolute_home, absolute_path)) == absolute_home
    except ValueError:
        inside_home = False
    if not inside_home:
        raise RuntimeError(f"Agent directory is outside the target user home: {path}")

    current = absolute_home
    relative_path = os.path.relpath(absolute_path, absolute_home)
    if relative_path == ".":
        return
    for component in relative_path.split(os.path.sep):
        current = os.path.join(current, component)
        if os.path.islink(current) or not os.path.isdir(current):
            raise RuntimeError(f"Refusing unsafe agent destination: {current}")
        result = run(
            ["chown", f"{account.pw_uid}:{account.pw_gid}", current],
            capture_output=True,
        )
        if result.returncode != 0:
            detail = command_error(result, "ownership change failed")
            raise RuntimeError(f"Could not set ownership for {current}: {detail}")


def browser_agent_skill_name(config: SetupConfig) -> str | None:
    """Return the browser workflow skill matching the selected capabilities."""

    playwright = config.browser_automation == "playwright"
    t3_preview = "t3code" in (config.web_interfaces or [])
    if playwright and t3_preview:
        return "basaltwater-browser-testing"
    if playwright:
        return "basaltwater-playwright-testing"
    if t3_preview:
        return "basaltwater-t3-preview-testing"
    return None


def agent_workflow_skill_names(config: SetupConfig) -> tuple[str, ...]:
    """Return workflow skills matching the declared desktop and browser tools."""

    names = BASE_AGENT_SKILL_NAMES
    if config.include_desktop or config.enable_rdp:
        names = (*names, "basaltwater-desktop")
    browser_skill = browser_agent_skill_name(config)
    if browser_skill is None:
        return names
    return (*names, browser_skill)


def _validate_managed_agent_skill_name(skill_name: str) -> None:
    if not skill_name or any(
        character not in "abcdefghijklmnopqrstuvwxyz0123456789-"
        for character in skill_name
    ):
        raise ValueError(f"Invalid managed agent skill name: {skill_name}")


def install_managed_agent_skills(
    username: str,
    agent_tools: StrList,
    skill_names: tuple[str, ...] = BASE_AGENT_SKILL_NAMES,
    *,
    source_root: str = AGENT_SKILLS_ROOT,
    reconcile_skill_names: tuple[str, ...] = (),
) -> bool:
    """Install managed bundles in each selected provider's personal catalog."""

    catalogs = skill_catalogs(agent_tools)
    if not catalogs:
        return False
    if not validate_username(username):
        raise ValueError(f"Invalid agent-skill username: {username}")
    account = pwd.getpwnam(username)
    home = account.pw_dir
    validate_filesystem_path(home, must_exist=True)
    validate_filesystem_path(source_root, must_exist=True)
    if os.path.islink(source_root) or not os.path.isdir(source_root):
        raise RuntimeError(f"Managed agent skill root is unsafe: {source_root}")

    for skill_name in (*skill_names, *reconcile_skill_names):
        _validate_managed_agent_skill_name(skill_name)
    source_bundles = (
        {skill_name: _source_bundle(Path(source_root) / skill_name) for skill_name in dict.fromkeys(skill_names)}
        if len(catalogs) > 1
        else None
    )
    changed = False
    for catalog in catalogs:
        uid, gid = account.pw_uid, account.pw_gid
        # Capability setup can install skills before the provider creates
        # its private configuration directory.
        agents_dir = Path(home)
        mode = 0o700 if catalog in (".claude", ANTIGRAVITY_CATALOG) else 0o755
        for component in Path(catalog).parts:
            agents_dir /= component
            changed = ensure_skill_directory(agents_dir, uid, gid, mode=mode) or changed
        skills_root = agents_dir / "skills"
        changed = ensure_skill_directory(skills_root, uid, gid) or changed
        for skill_name in skill_names:
            changed = install_skill_bundle(
                Path(source_root) / skill_name,
                skills_root / skill_name,
                uid,
                gid,
                source_files=source_bundles[skill_name] if source_bundles is not None else None,
            ) or changed
        for skill_name in set(reconcile_skill_names).difference(skill_names):
            changed = remove_skill_bundle(skills_root / skill_name, uid) or changed
        if catalog == ANTIGRAVITY_CATALOG and (manifest := legacy_antigravity_manifest(Path(home), uid)):
            manifest.unlink()
            print(f"  ✓ Removed the old generated Antigravity skill list: {manifest}")
            changed = True
    return changed


def reconcile_agent_workflow_skills(config: SetupConfig) -> bool:
    """Install the selected workflow catalog and remove stale browser variants."""

    return install_managed_agent_skills(
        config.username,
        config.selected_agent_tools(),
        agent_workflow_skill_names(config),
        reconcile_skill_names=(*BROWSER_AGENT_SKILL_NAMES, "basaltwater-desktop"),
    )


def install_agent_workflow_skills(config: SetupConfig) -> None:
    """Install or refresh the base workflow skills selected for an agent VM."""

    selected_tools = config.selected_agent_tools()
    if not SKILL_AGENT_TOOLS.intersection(selected_tools):
        return
    if is_dry_run():
        print("  [DRY-RUN] Would install managed agent workflow skills")
        return
    changed = reconcile_agent_workflow_skills(config)
    if changed:
        print("  Installed managed agent workflow skills")
    else:
        print("  Managed agent workflow skills already installed")


def install_agent_cli_launcher(config: SetupConfig) -> None:
    """Install a target-user launcher for agent diagnostics and maintenance."""
    if is_dry_run():
        print("  [DRY-RUN] Would install the agent VM management command")
        return

    validate_filesystem_path(AGENT_CLI_SOURCE, must_exist=True)
    if os.path.islink(AGENT_CLI_SOURCE) or not os.path.isfile(AGENT_CLI_SOURCE):
        raise RuntimeError(
            f"Agent management source is not a regular file: {AGENT_CLI_SOURCE}"
        )

    user_home = get_user_home(config.username)
    bin_dir = os.path.join(user_home, ".local", "bin")
    launcher_paths = [
        os.path.join(bin_dir, name)
        for name in (LAUNCHER_NAME,)
    ]
    for launcher_path in launcher_paths:
        _reject_symlinked_agent_destination(launcher_path)
    _prepare_agent_local_bin(config, user_home)
    for launcher_path in launcher_paths:
        _install_agent_cli_wrapper(config, launcher_path)


def _install_agent_cli_wrapper(config: SetupConfig, launcher_path: str) -> None:
    """Reconcile one launcher, retaining the existing ownership contract."""
    bin_dir = os.path.dirname(launcher_path)

    content = (
        "#!/bin/sh\n"
        f"{_AGENT_CLI_MARKER}\n"
        f"exec /usr/bin/python3 {shlex.quote(AGENT_CLI_SOURCE)} \"$@\"\n"
    )
    if os.path.lexists(launcher_path):
        if not os.path.isfile(launcher_path):
            raise RuntimeError(f"Refusing unsafe agent launcher: {launcher_path}")
        try:
            with open(launcher_path, encoding="utf-8") as file_obj:
                existing = file_obj.read()
        except OSError as exc:
            raise RuntimeError(
                f"Could not inspect agent launcher: {launcher_path}"
            ) from exc
        if _AGENT_CLI_MARKER not in existing:
            if not os.access(launcher_path, os.X_OK):
                raise RuntimeError(
                    f"Existing unmanaged agent launcher is not executable: {launcher_path}"
                )
            _ensure_agent_shell_path(config)
            print(f"  Existing management launcher retained: {launcher_path}")
            return
        if existing == content:
            os.chmod(launcher_path, 0o755)
            _chown_path(config, launcher_path)
            _ensure_agent_shell_path(config)
            print(f"  Agent VM management command already installed: {launcher_path}")
            return

    descriptor, temporary = tempfile.mkstemp(dir=bin_dir, prefix=".basaltwater-")
    try:
        os.fchmod(descriptor, 0o755)
        with os.fdopen(descriptor, "w", encoding="utf-8") as file_obj:
            descriptor = -1
            file_obj.write(content)
            file_obj.flush()
            os.fsync(file_obj.fileno())
        os.replace(temporary, launcher_path)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if os.path.exists(temporary):
            os.unlink(temporary)

    _chown_path(config, launcher_path)
    _ensure_agent_shell_path(config)
    print(f"  Installed agent VM management command: {launcher_path}")


def _github_cli_package_supports_t3() -> bool | None:
    """Check the installed Debian package, if present."""
    package = run(
        ["dpkg-query", "-W", "-f=${db:Status-Status} ${Version}", "--", "gh"],
        check=False, capture_output=True,
    )
    status, _, version = (package.stdout or "").strip().partition(" ")
    if package.returncode != 0 or status != "installed" or not version:
        return None
    upstream_version = version.rsplit(":", 1)[-1]
    comparison = run(
        ["dpkg", "--compare-versions", upstream_version, "ge", _T3_GITHUB_CLI_MINIMUM],
        check=False,
    )
    return comparison.returncode == 0


def install_github_cli(config: SetupConfig) -> None:
    """Install GitHub CLI and reconcile older Debian packages for T3 Code."""
    t3_selected = "t3code" in (config.web_interfaces or ())
    if is_dry_run():
        action = "ensure T3-compatible GitHub CLI" if t3_selected else "install GitHub CLI"
        print(f"  [DRY-RUN] Would {action}")
        return

    if path := _tool_path(config, "gh"):
        if not t3_selected:
            print("  GitHub CLI already installed")
            return
        supports_t3 = (
            _github_cli_package_supports_t3() if os.path.realpath(path) == "/usr/bin/gh" else None
        )
        if supports_t3 is None:
            print(
                "  Existing GitHub CLI retained. T3 Code requires "
                f"gh {_T3_GITHUB_CLI_MINIMUM} or newer for GitHub CLI authentication."
            )
            return
        if supports_t3:
            print("  GitHub CLI already installed and compatible with T3 Code")
            return

    os.environ["DEBIAN_FRONTEND"] = "noninteractive"
    if missing := missing_packages(("ca-certificates", "curl", "gpg")):
        run(["apt-get", "install", "-y", "-qq", *missing])
    run("install -m 0755 -d /etc/apt/keyrings")
    run(
        "curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg "
        "-o /etc/apt/keyrings/githubcli-archive-keyring.gpg"
    )
    run(["chmod", "go+r", "/etc/apt/keyrings/githubcli-archive-keyring.gpg"])

    arch_result = run("dpkg --print-architecture", capture_output=True)
    arch = arch_result.stdout.strip() or "amd64"
    source_line = (
        f"deb [arch={arch} signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] "
        "https://cli.github.com/packages stable main\n"
    )
    github_cli_source = "/etc/apt/sources.list.d/github-cli.list"
    with open(github_cli_source, "w", encoding="utf-8") as file_obj:
        file_obj.write(source_line)

    run([
        "apt-get",
        *APT_LOCK_OPTIONS,
        *APT_UPDATE_OPTIONS,
        "-o", f"Dir::Etc::sourcelist={github_cli_source}",
        "-o", "Dir::Etc::sourceparts=-",
        "--no-list-cleanup",
        "update",
        "-qq",
    ])
    install_command = ["apt-get", "install", "-y", "-qq", "gh"]
    if t3_selected:
        installed = install_with_verify(
            f"GitHub CLI {_T3_GITHUB_CLI_MINIMUM} or newer", install_command,
            lambda: _github_cli_package_supports_t3() is True,
        )
        if not installed:
            raise RuntimeError(
                f"T3 Code requires GitHub CLI {_T3_GITHUB_CLI_MINIMUM} or newer for CLI authentication"
            )
    elif not install_package("GitHub CLI", "gh", install_command):
        raise RuntimeError("GitHub CLI installation failed")


def install_git_for_agent_repositories(config: SetupConfig) -> None:
    """Install Git and apply safe defaults for target-side repositories."""
    if shutil.which("git"):
        print("  Git already installed")
    elif is_dry_run():
        print("  [DRY-RUN] Would install Git for agent repositories")
    else:
        os.environ["DEBIAN_FRONTEND"] = "noninteractive"
        if not install_package(
            "Git", "git", ["apt-get", "install", "-y", "-qq", "git"]
        ):
            raise RuntimeError("Git installation failed")

    _configure_git_default_branch(config)


def _configure_git_default_branch(config: SetupConfig) -> None:
    """Use ``main`` for new repositories unless the user chose another default."""

    if is_dry_run():
        print("  [DRY-RUN] Would ensure new Git repositories default to main")
        return

    user_home = get_user_home(config.username)
    existing = _run_as_login_user(
        config.username,
        user_home,
        "git config --global --get init.defaultBranch",
        check=False,
        capture_output=True,
        login_shell=False,
    )
    if existing.returncode == 0 and (existing.stdout or "").strip():
        print("  Existing Git default branch retained")
        return
    if existing.returncode not in {0, 1}:
        detail = command_error(existing, "git config failed")
        raise RuntimeError(f"Could not inspect target Git default branch: {detail}")

    configured = _run_as_login_user(
        config.username,
        user_home,
        "git config --global init.defaultBranch main",
        check=False,
        capture_output=True,
        login_shell=False,
    )
    if configured.returncode != 0:
        detail = command_error(configured, "git config failed")
        raise RuntimeError(f"Could not configure target Git default branch: {detail}")
    print("  Configured new Git repositories to use main")


def install_git_lfs_for_agent_repositories(config: SetupConfig) -> None:
    """Install Git LFS and initialize it for the target login user."""
    if is_dry_run():
        print("  [DRY-RUN] Would install and initialize Git LFS")
        return

    if not shutil.which("git-lfs"):
        os.environ["DEBIAN_FRONTEND"] = "noninteractive"
        if not install_package("Git LFS", "git-lfs", ["apt-get", "install", "-y", "-qq", "git-lfs"]):
            raise RuntimeError("Git LFS installation failed")

    result = _run_as_login_user(
        config.username,
        get_user_home(config.username),
        "git lfs install",
        check=False,
        capture_output=True,
        login_shell=False,
    )
    if result.returncode != 0:
        detail = command_error(result, "initialization failed")
        raise RuntimeError(f"Git LFS user initialization failed: {detail}")

    verification = _run_as_login_user(
        config.username,
        get_user_home(config.username),
        "git lfs version",
        check=False,
        capture_output=True,
        login_shell=False,
    )
    if verification.returncode != 0:
        raise RuntimeError("Git LFS installation could not be verified")
    print("  Git LFS installed and initialized")


def _tool_path(
    config: SetupConfig,
    command: str,
    extra_path: str = "",
) -> str | None:
    """Return the executable resolved by the target user's managed PATH."""

    user_home = get_user_home(config.username)
    path_prefix = '$HOME/.local/bin:$HOME/.opencode/bin'
    if extra_path:
        path_prefix = f"{extra_path}:{path_prefix}"
    result = _run_as_login_user(
        config.username,
        user_home,
        f'export PATH="{path_prefix}:$PATH" && type -P -- {shlex.quote(command)}',
        check=False,
        capture_output=True,
        command_stdout_only=True,
    )
    if result.returncode != 0:
        return None
    path = (result.stdout or "").removesuffix("\n")
    if "\n" in path or not os.path.isabs(path):
        return None
    return path


def _tool_available(config: SetupConfig, command: str, extra_path: str = "") -> bool:
    path = _tool_path(config, command, extra_path)
    if command not in ("codex", "claude"):
        return path is not None
    label = "Codex CLI" if command == "codex" else "Claude Code"
    if path is None:
        destination = os.path.join(get_user_home(config.username), ".local", "bin", command)
        if os.path.lexists(destination):
            raise RuntimeError(f"{label} cannot run from {destination}. Inspect the existing entry.")
        return False

    # Fresh installs and externally managed binaries skip the setup updater.
    # Verify the executable before T3 starts, without requiring a login.
    validate_filesystem_path(path)
    try:
        result = _run_as_login_user(
            config.username, get_user_home(config.username), shlex.join([path, "--version"]),
            check=False, capture_output=True, timeout=20, command_stdout_only=True,
        )
    except (TimeoutError, UnicodeError):
        raise RuntimeError(f"{label} version check failed for {path}") from None
    number = r"v?([0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?)"
    pattern = r"codex(?:-cli)? " + number if command == "codex" else number + r"(?: \(Claude Code\))?"
    version = re.fullmatch(pattern, (result.stdout or "").strip())
    if result.returncode != 0 or version is None:
        raise RuntimeError(f"{label} version check failed for {path}. Check the target user's executable.")
    print(f"  {label} available at {path} ({version[1]})")
    return True


def _ensure_agent_shell_path(config: SetupConfig) -> None:
    user_home = get_user_home(config.username)
    _ensure_user_tool_shell_environment(config.username, user_home)


def _install_script_tool(
    config: SetupConfig,
    *,
    command: str,
    label: str,
) -> None:
    from lib.vendor_installer import installer_command
    if is_dry_run():
        print(f"  [DRY-RUN] Would install {label}")
        return

    if _tool_available(config, command):
        _ensure_agent_shell_path(config)
        print(f"  {label} already installed")
        return

    user_home = get_user_home(config.username)
    if command == "opencode":
        destination = os.path.join(user_home, ".opencode", "bin", command)
        _reject_symlinked_agent_destination(destination)
        if os.path.lexists(destination):
            raise RuntimeError(f"OpenCode cannot run from {destination}. Inspect the existing entry.")
    if command == "claude":
        account = pwd.getpwnam(config.username)
        ensure_skill_directory(Path(user_home) / ".claude", account.pw_uid, account.pw_gid, mode=0o700)

    os.environ["DEBIAN_FRONTEND"] = "noninteractive"
    if missing := missing_packages(("ca-certificates", "curl", "bash")):
        run(["apt-get", "install", "-y", "-qq", *missing])

    _prepare_agent_local_bin(config, user_home)
    result = _run_as_login_user(
        config.username,
        user_home,
        installer_command(command),
        check=False,
    )
    _ensure_agent_shell_path(config)

    if result.returncode != 0 or not _tool_available(config, command):
        raise RuntimeError(f"{label} installation failed")

    _mark_agent_current(config, command)
    print(f"  {label} installed")


def _mark_agent_current(config: SetupConfig, command: str) -> None:
    current = getattr(config, _FRESH_AGENT_TOOLS_ATTRIBUTE, None)
    if not isinstance(current, set):
        current = set()
        setattr(config, _FRESH_AGENT_TOOLS_ATTRIBUTE, current)
    current.add(command)


def install_codex(config: SetupConfig) -> None:
    """Install Codex CLI with OpenAI's official user-scoped installer."""
    _install_script_tool(
        config,
        command="codex",
        label="Codex CLI",
    )


def configure_codex_auth_maintenance(config: SetupConfig) -> None:
    """Keep file-backed Codex ChatGPT authentication fresh on live VMs."""

    user_home = get_user_home(config.username)
    user_path = os.pathsep.join(
        (
            os.path.join(user_home, ".local", "bin"),
            os.path.join(user_home, ".opencode", "bin"),
            "/usr/local/bin",
            "/usr/bin",
            "/bin",
        )
    )
    configured = configure_maintenance_timer(
        service_name="codex-auth-maintenance",
        service_desc="Maintain renewable Codex authentication",
        timer_desc="Check renewable Codex authentication daily",
        script_path=(
            "/opt/basaltwater/common/service_tools/codex_auth_maintenance.py"
        ),
        schedule="daily",
        on_boot_sec="15min",
        check_name="Codex authentication",
        user=config.username,
        environment={
            "CODEX_HOME": os.path.join(user_home, ".codex"),
            "HOME": user_home,
            "LOGNAME": config.username,
            "PATH": user_path,
            "USER": config.username,
            "XDG_CACHE_HOME": os.path.join(user_home, ".cache"),
            "XDG_CONFIG_HOME": os.path.join(user_home, ".config"),
            "XDG_DATA_HOME": os.path.join(user_home, ".local", "share"),
            "XDG_STATE_HOME": os.path.join(user_home, ".local", "state"),
        },
        sandbox_user_service=True,
        writable_paths=(os.path.join(user_home, ".codex"),),
        timeout="2min",
        purpose="credential maintenance",
    )
    if not configured:
        raise RuntimeError("Codex authentication maintenance timer failed verification")


def run_codex_auth_maintenance(config: SetupConfig) -> None:
    """Renew target credentials, authorizing a new login when requested."""

    if is_dry_run():
        print("  [DRY-RUN] Would check Codex authentication freshness")
        return

    maintenance_script = os.path.join(
        os.path.dirname(__file__),
        "service_tools",
        "codex_auth_maintenance.py",
    )
    validate_filesystem_path(maintenance_script, must_exist=True)
    if os.path.islink(maintenance_script) or not os.path.isfile(maintenance_script):
        raise RuntimeError(
            f"Codex authentication maintenance source is not a regular file: "
            f"{maintenance_script}"
        )

    user_home = get_user_home(config.username)
    result = _run_as_login_user(
        config.username,
        user_home,
        shlex.join(["/usr/bin/python3", maintenance_script]),
        check=False,
        capture_output=True,
    )
    if config.agent_auth_source in {"login", "check"}:
        metadata = inspect_codex_auth_file(os.path.join(user_home, ".codex", "auth.json"))
        if result.returncode == 0 and metadata.get("status") == "current":
            print("  ✓ Existing Codex authentication retained")
            return
        if config.agent_auth_source == "check":
            raise RuntimeError(
                "Codex authorization required. From your controller run "
                f"basaltw agent auth login {config.host} {config.username}, "
                "then rerun setup; unattended setup does not start a login."
            )
        print("  Codex requires authorization; starting a target-owned ChatGPT subscription login", flush=True)
        login_script = os.path.join(os.path.dirname(__file__), "service_tools", "codex_auth_login.py")
        validate_filesystem_path(login_script, must_exist=True)
        result = _run_as_login_user(
            config.username, user_home,
            shlex.join(["/usr/bin/python3", "-u", login_script, "--setup"]),
            check=False, capture_output=False,
        )
        if result.returncode != 0:
            raise RuntimeError("Codex authorization did not complete; rerun setup or use basaltw agent auth login HOST USER")
        print("  ✓ Codex subscription authentication configured")
        return
    if result.returncode == 0:
        print("  ✓ Codex authentication freshness check completed")
    else:
        # The maintenance helper emits only fixed categories and safe metadata;
        # vendor stderr and credential contents never reach this stream.
        for line in (result.stdout or "").splitlines():
            print(f"  {line}")
        print(
            "  ⚠ Codex authentication remains unhealthy; the agent readiness "
            "check will report the required follow-up",
            file=sys.stderr,
        )


def install_claude(config: SetupConfig) -> None:
    """Install Claude Code with Anthropic's official native installer."""
    _install_script_tool(
        config,
        command="claude",
        label="Claude Code",
    )


def install_opencode(config: SetupConfig) -> None:
    """Install OpenCode with its official user-scoped installer."""
    from lib.opencode_version import opencode_version
    from lib.vendor_installer import installer_command

    _install_script_tool(
        config,
        command="opencode",
        label="OpenCode",
    )
    if not config.install_opencode or is_dry_run():
        return
    current = getattr(config, _FRESH_AGENT_TOOLS_ATTRIBUTE, None)
    if isinstance(current, set) and "opencode" in current:
        return

    # The provider hook and its dependencies are version-specific. Refresh
    # the existing vendor install before qualifying the hook and starting T3.
    home = get_user_home(config.username)
    path = _tool_path(config, "opencode")
    if path != os.path.join(home, ".opencode", "bin", "opencode") or not user_paths.path_within(path, home):
        return
    validate_filesystem_path(path)
    try:
        version = _run_as_login_user(
            config.username, home, shlex.join([path, "--version"]),
            check=False, capture_output=True, timeout=20, command_stdout_only=True,
        )
    except (TimeoutError, UnicodeError):
        raise RuntimeError("OpenCode version check failed before update") from None
    parsed = opencode_version(version.stdout or "")
    if version.returncode != 0 or not parsed:
        raise RuntimeError("OpenCode version check failed before update")
    if parsed[0] == 1:
        # The v1 updater follows its own channel and cannot switch majors.
        _reject_symlinked_agent_destination(path)
        result = _run_as_login_user(config.username, home, installer_command("opencode"), check=False)
        if result.returncode:
            raise RuntimeError("OpenCode 2 installation failed before context setup")
        _mark_agent_current(config, "opencode")
    elif parsed[0] == 2 and "t3code" in (config.web_interfaces or []):
        _update_selected_agent_tools(config, ["opencode"])
        _mark_agent_current(config, "opencode")


def install_antigravity(config: SetupConfig) -> None:
    """Make Google's CLI available without taking over an existing executable."""
    from lib.vendor_installer import installer_command

    if is_dry_run():
        print("  [DRY-RUN] Would ensure Antigravity CLI is available for the target user")
        return

    user_home = get_user_home(config.username)
    path = _tool_path(config, "agy")
    if path is None:
        if platform.machine() not in {"x86_64", "amd64", "aarch64", "arm64"}:
            raise RuntimeError("Antigravity CLI installation requires x86-64 or ARM64")
        destination = os.path.join(user_home, ".local", "bin", "agy")
        if os.path.lexists(destination):
            raise RuntimeError(f"Antigravity CLI cannot run from {destination}; inspect the existing entry")
        account = pwd.getpwnam(config.username)
        gemini_dir = Path(user_home)
        for component in Path(ANTIGRAVITY_CATALOG).parts:
            gemini_dir /= component
            ensure_skill_directory(gemini_dir, account.pw_uid, account.pw_gid, mode=0o700)
        # Debian supplies the installer's coreutils and tar as essential packages.
        if missing := missing_packages(("ca-certificates", "curl", "bash")):
            run(["apt-get", "install", "-y", "-qq", *missing],
                env={**os.environ, "DEBIAN_FRONTEND": "noninteractive"})
        _prepare_agent_local_bin(config, user_home)
        _run_as_login_user(config.username, user_home, installer_command("antigravity"))
        _ensure_agent_shell_path(config)
        path = _tool_path(config, "agy")
        if path is None:
            raise RuntimeError("Google's installer did not make agy available to the target user")
    else:
        _ensure_agent_shell_path(config)

    validate_filesystem_path(path)
    try:
        result = _run_as_login_user(
            config.username, user_home,
            f"{DISABLE_AUTO_UPDATE}=true {shlex.join([path, '--version'])}",
            check=False, capture_output=True, timeout=15,
            command_stdout_only=True,
        )
    except (TimeoutError, UnicodeError):
        raise RuntimeError(f"Antigravity CLI version check failed for {path}; inspect the executable") from None
    version = parse_antigravity_version(result.stdout, result.stderr)
    if result.returncode != 0 or version is None:
        raise RuntimeError(f"Antigravity CLI version check failed for {path}; inspect the executable")
    print(f"  Antigravity CLI available at {path} ({version})")
    if "t3code" in (config.web_interfaces or ()):
        parsed = antigravity_version_tuple(version)
        if parsed is not None and parsed < ANTIGRAVITY_T3_MINIMUM_VERSION:
            print(
                f"  Warning: Antigravity CLI {version} is below T3 Code's 1.5.1 minimum; "
                "update it with `agy update` or in T3 Code provider settings."
            )
        elif parsed is not None and parsed < ANTIGRAVITY_T3_RECOMMENDED_VERSION:
            print(
                f"  Warning: Antigravity CLI {version} is below T3 Code's recommended 1.5.22+; "
                "update it with `agy update` or in T3 Code provider settings."
            )
        t3_dirs = {
            os.path.join(user_home, ".local", "bin"),
            os.path.join(user_home, ".opencode", "bin"),
            "/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin",
        }
        nvm_dir = os.path.join(user_home, ".nvm")
        if os.path.dirname(path) not in t3_dirs and not user_paths.path_within(path, nvm_dir):
            print(
                "  Warning: agy is outside T3 Code's default service PATH; set it as the Command "
                "in T3 Code's Antigravity provider settings if you want T3 to reuse it."
            )
    print("  For terminal sign-in, run agy login --no-browser as the target user.")


def update_managed_agent_tools(config: SetupConfig) -> None:
    """Update selected user-scoped terminal agents after setup installation."""

    from lib.agent.cli import AGENT_UPDATE_TOOLS

    requested = [
        tool
        for tool in AGENT_UPDATE_TOOLS
        if tool in config.selected_agent_tools()
    ]
    current = getattr(config, _FRESH_AGENT_TOOLS_ATTRIBUTE, set())
    if not isinstance(current, set):
        current = set()
    skipped = [tool for tool in requested if tool in current]
    selected = [tool for tool in requested if tool not in current]
    if skipped:
        print(
            "  Skipping redundant agent update for tools already current in this setup: "
            + ", ".join(skipped)
        )
    if not selected:
        return
    _update_selected_agent_tools(config, selected)


def _update_selected_agent_tools(config: SetupConfig, selected: list[str]) -> None:
    if is_dry_run():
        print(
            "  [DRY-RUN] Would update managed agent tools: "
            + ", ".join(selected)
        )
        return
    user_home = get_user_home(config.username)
    externally_managed = [
        tool
        for tool in selected
        if (path := _tool_path(config, tool)) is not None
        and not user_paths.path_within(path, user_home)
    ]
    if externally_managed:
        selected = [tool for tool in selected if tool not in externally_managed]
        print(
            "  Skipping agent updates for externally managed executables: "
            + ", ".join(externally_managed)
            + " (the owning package manager controls these tools)"
        )
    if not selected:
        return

    validate_filesystem_path(AGENT_CLI_SOURCE, must_exist=True)
    if os.path.islink(AGENT_CLI_SOURCE) or not os.path.isfile(AGENT_CLI_SOURCE):
        raise RuntimeError(
            f"Agent management source is not a regular file: {AGENT_CLI_SOURCE}"
        )

    update_command = " ".join(
        (
            "/usr/bin/python3",
            shlex.quote(AGENT_CLI_SOURCE),
            "agent",
            "update",
            "--tools-only-readiness",
            *(
                item
                for tool in selected
                for item in ("--tool", shlex.quote(tool))
            ),
        )
    )
    print(
        "  Updating managed agent tools: "
        + ", ".join(selected)
        + " (vendor checks may take a while)"
    )
    result = _run_as_login_user(
        config.username,
        user_home,
        update_command,
        check=False,
        capture_output=True,
    )
    output = [
        str(stream).strip()
        for stream in (result.stdout, result.stderr)
        if stream and str(stream).strip()
    ]
    if result.returncode != 0:
        stdout_text = str(result.stdout or "")
        tools_ready = "✓ post-update readiness (selected tools): healthy" in stdout_text
        failed_tools: list[str] = []
        all_recoverable = True
        for line in stdout_text.splitlines():
            stripped = line.strip()
            if not stripped.startswith("✗ "):
                continue
            body = stripped[2:]
            tool_name, separator, reason = body.partition(":")
            if not separator or tool_name.strip() not in selected:
                continue
            reason_text = reason.strip()
            recoverable_line = (
                "rollback verification failed" not in reason_text
                and (
                    reason_text.startswith(("download_error", "updater_exit"))
                    or "; rollback restored" in reason_text
                )
            )
            if not recoverable_line:
                all_recoverable = False
                break
            failed_tools.append(tool_name.strip())
        if tools_ready and failed_tools and all_recoverable:
            from lib.package_update_errors import (
                PackageUpdateFailure,
                format_deferred_update_warning,
                record_deferred_update,
            )

            failure = PackageUpdateFailure(
                manager="agent",
                category="upstream_update",
                upstream=True,
                recoverable=True,
                summary=f"Managed agent update deferred for {', '.join(failed_tools)}; existing tools remain healthy",
                guidance="Inspect the private agent update record and retry `basaltw agent update --tools-only-readiness` later.",
                affected=tuple(failed_tools),
            )
            record_deferred_update(
                config,
                scope="managed_agents",
                step="Updating managed agent tools",
                failure=failure,
            )
            warning, guidance = format_deferred_update_warning(
                failure,
                continuing_detail="Continuing setup; other managed agents and setup steps still ran.",
            )
            print(warning, flush=True)
            print(guidance, flush=True)
            if any(
                "Warning: broader post-update readiness is unhealthy" in item
                for item in output
            ):
                print(
                    "  ⚠ Broader host/T3 readiness reported unhealthy. "
                    "Run `basaltw agent doctor --capability host --capability t3code` to inspect it."
                )
            return
        detail = "\n".join(output) or "update failed"
        if len(detail) > 2000:
            head_length = 1000
            tail_length = 2000 - head_length
            detail = (
                detail[:head_length].rstrip()
                + "\n... output omitted ...\n"
                + detail[-tail_length:].lstrip()
            )
        raise RuntimeError(
            f"Managed agent update failed ({', '.join(selected)}): {detail}"
        )
    if any(
        "Warning: broader post-update readiness is unhealthy" in item
        for item in output
    ):
        print(
            "  ⚠ Managed agent tools are current; broader host/T3 readiness "
            "reported unhealthy. Run `basaltw agent doctor --capability host "
            "--capability t3code` to inspect it."
        )
    print("  Managed agent tools are current: " + ", ".join(selected))


def _payload_path(*parts: str) -> str:
    return os.path.join(REMOTE_AGENT_PAYLOAD_DIR, *parts)


def _reject_symlinked_agent_destination(path: str) -> None:
    """Reject symlinked path components in an agent destination before writing.

    Do not recursively inspect an existing agent directory. Codex and other
    tools may keep legitimate runtime symlinks in temporary or cache trees
    beneath their configuration directories; only the path being written and
    its ancestors need to be protected here.
    """
    absolute_path = os.path.abspath(path)
    current = os.path.sep
    for component in absolute_path.split(os.path.sep):
        if not component:
            continue
        current = os.path.join(current, component)
        if os.path.lexists(current) and os.path.islink(current):
            raise RuntimeError(f"Refusing symlinked agent destination: {current}")


def _ensure_agent_directory(path: str, mode: int = 0o700) -> None:
    """Create a directory without accepting symlinked path components."""
    absolute_path = os.path.abspath(path)
    current = os.path.sep
    for component in absolute_path.split(os.path.sep):
        if not component:
            continue
        current = os.path.join(current, component)
        if os.path.lexists(current):
            if os.path.islink(current) or not os.path.isdir(current):
                raise RuntimeError(f"Refusing unsafe agent destination: {current}")
            continue
        os.mkdir(current, mode)

    _reject_symlinked_agent_destination(absolute_path)


def _prepare_agent_local_bin(config: SetupConfig, user_home: str) -> str:
    """Create a writable target-user ``~/.local/bin`` directory.

    Setup runs as root, while vendor agent installers run as the target user.
    Repair the complete user-scoped ``.local`` tree so earlier root-created
    directories cannot block an installer's atomic link or file replacement.
    """

    local_dir = os.path.join(user_home, ".local")
    bin_dir = os.path.join(local_dir, "bin")
    _ensure_agent_directory(bin_dir, mode=0o755)
    _chown_path(config, local_dir)
    return bin_dir


def _agent_payload_entries(source: str, destination: str) -> list[tuple[str, str, int]]:
    """Validate all paths before copying, without traversing unrelated user files."""
    try:
        entries = list(os.scandir(source))
    except OSError as exc:
        raise RuntimeError(f"Could not inspect agent payload: {source}") from exc

    planned = []
    for entry in entries:
        source_entry = entry.path
        destination_entry = os.path.join(destination, entry.name)
        if entry.is_symlink():
            raise RuntimeError(f"Refusing symlinked agent payload: {source_entry}")
        _reject_symlinked_agent_destination(destination_entry)
        mode = entry.stat(follow_symlinks=False).st_mode
        if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
            raise RuntimeError(f"Refusing unsupported agent payload entry: {source_entry}")
        if os.path.lexists(destination_entry):
            existing = os.lstat(destination_entry)
            if stat.S_IFMT(mode) != stat.S_IFMT(existing.st_mode) or (
                stat.S_ISREG(mode) and existing.st_nlink != 1
            ):
                raise RuntimeError(f"Refusing unsafe agent destination: {destination_entry}")
        planned.append((source_entry, destination_entry, mode))
        if stat.S_ISDIR(mode):
            planned.extend(_agent_payload_entries(source_entry, destination_entry))
    return planned


def _copy_payload_directory(config: SetupConfig, source: str, destination: str, label: str) -> None:
    if not os.path.isdir(source):
        print(f"  No {label} payload found")
        return
    if os.path.islink(source):
        raise RuntimeError(f"Refusing symlinked agent payload: {source}")

    _reject_symlinked_agent_destination(destination)
    _ensure_agent_directory(destination)
    entries = _agent_payload_entries(source, destination)
    _reject_symlinked_agent_destination(destination)
    _chown_user_directory_chain(config, get_user_home(config.username), destination)
    account = pwd.getpwnam(config.username)
    for original, target, mode in entries:
        _reject_symlinked_agent_destination(target)
        if stat.S_ISDIR(mode):
            # copytree would apply staging permissions to existing private directories.
            os.makedirs(target, mode=0o700, exist_ok=True)
            os.chown(target, account.pw_uid, account.pw_gid, follow_symlinks=False)
            continue
        # Replace the entry without truncating a live file or following a new link.
        descriptor, temporary = tempfile.mkstemp(dir=os.path.dirname(target), prefix=".basaltwater-")
        try:
            with os.fdopen(descriptor, "wb") as output:
                with open(original, "rb") as incoming:
                    shutil.copyfileobj(incoming, output)
                os.fchmod(output.fileno(), 0o700 if mode & stat.S_IXUSR else 0o600)
                os.fchown(output.fileno(), account.pw_uid, account.pw_gid)
            os.replace(temporary, target)
        finally:
            if os.path.lexists(temporary):
                os.unlink(temporary)
    print(f"  Copied {label} config")


def _copy_secret_file(
    config: SetupConfig,
    source: str,
    destination: str,
    label: str,
    *,
    credential_tool: str | None = None,
) -> bool:
    """Seed credentials, refreshing only known-stale Codex auth state."""

    if not os.path.isfile(source):
        print(f"  No {label} credential payload found")
        return False

    destination_parent = os.path.dirname(destination)
    _reject_symlinked_agent_destination(destination_parent)
    _ensure_agent_directory(destination_parent)
    _reject_symlinked_agent_destination(destination)
    _chown_user_directory_chain(config, get_user_home(config.username), destination_parent)
    if os.path.lexists(destination):
        existing = os.lstat(destination)
        if not stat.S_ISREG(existing.st_mode) or existing.st_nlink != 1:
            raise RuntimeError(f"Refusing unsafe agent credential: {destination}")
        os.chmod(destination, 0o600)
        _chown_path(config, destination)
        if credential_tool == "codex":
            target_metadata = inspect_codex_auth_file(destination)
            warning = codex_auth_warning(target_metadata)
            source_metadata = inspect_codex_auth_file(source)
            if (
                target_metadata.get("status") in {"refresh_required", "refresh_due", "expires_soon"}
                and source_metadata.get("auth_mode") == "chatgpt"
                and source_metadata.get("refresh_token_present") is True
                and source_metadata.get("status") in {"refresh_required", "refresh_due", "expires_soon"}
            ):
                return _recover_staged_codex_credential(config, source, destination)
            if (
                target_metadata.get("status") in {
                    "refresh_required", "refresh_due", "expires_soon",
                }
                and source_metadata.get("status") == "current"
                and codex_auth_warning(source_metadata) is None
            ):
                descriptor, temporary = tempfile.mkstemp(
                    dir=destination_parent,
                    prefix=".basaltwater-auth-",
                )
                try:
                    os.fchmod(descriptor, 0o600)
                    with (
                        open(source, "rb") as source_file,
                        os.fdopen(descriptor, "wb") as destination_file,
                    ):
                        descriptor = -1
                        shutil.copyfileobj(source_file, destination_file)
                        destination_file.flush()
                        os.fsync(destination_file.fileno())
                    _reject_symlinked_agent_destination(destination)
                    if os.path.islink(destination) or not os.path.isfile(
                        destination
                    ):
                        raise RuntimeError(
                            f"Refusing unsafe agent credential: {destination}"
                        )
                    os.replace(temporary, destination)
                finally:
                    if descriptor >= 0:
                        os.close(descriptor)
                    if os.path.exists(temporary):
                        os.unlink(temporary)
                os.chmod(destination, 0o600)
                _chown_path(config, destination)
                print("  Refreshed outdated Codex credentials")
                return True
            if warning:
                print(f"  Warning: existing target: {warning}")
        print(
            f"  Existing {label} credentials retained; setup seeds missing "
            "credentials and refreshes only known-outdated Codex credentials"
        )
        return False

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    file_descriptor = os.open(destination, flags, 0o600)
    try:
        with open(source, "rb") as source_file, os.fdopen(file_descriptor, "wb") as destination_file:
            file_descriptor = -1
            shutil.copyfileobj(source_file, destination_file)
    finally:
        if file_descriptor >= 0:
            os.close(file_descriptor)
    os.chmod(destination, 0o600)
    _chown_path(config, destination)
    print(f"  Seeded {label} credentials")
    return True


def _credential_recovery_source(path: str) -> str:
    """Resolve only setup's managed payload alias, never nested symlinks."""

    from lib.setup_payloads import PAYLOAD_ROOT

    validate_filesystem_path(path, must_exist=True)
    source = os.path.abspath(path)
    alias = os.path.abspath(REMOTE_AGENT_PAYLOAD_DIR)
    if os.path.commonpath((source, alias)) == alias and os.path.islink(alias):
        _reject_symlinked_agent_destination(os.path.dirname(alias))
        target = os.readlink(alias)
        lease = os.path.dirname(target)
        root = os.path.abspath(PAYLOAD_ROOT)
        if (
            not os.path.isabs(target)
            or os.path.normpath(target) != target
            or os.path.basename(target) != "agent_payload"
            or not os.path.basename(lease).startswith("payload-")
            or os.path.dirname(lease) != root
            or os.lstat(alias).st_uid != os.getuid()
        ):
            raise RuntimeError("Refusing unmanaged agent payload link")
        for directory in (root, lease, target):
            _reject_symlinked_agent_destination(directory)
            info = os.lstat(directory)
            if (
                not stat.S_ISDIR(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_mode & 0o077
            ):
                raise RuntimeError("Refusing unsafe agent payload directory")
        source = os.path.join(target, os.path.relpath(source, alias))
    _reject_symlinked_agent_destination(source)
    return source


def _recover_staged_codex_credential(
    config: SetupConfig, source: str, destination: str,
) -> bool:
    """Renew a supplied credential privately before replacing an overdue login."""

    source = _credential_recovery_source(source)

    def read_tokens(path: str) -> dict:
        _reject_symlinked_agent_destination(path)
        with open(path, "rb") as stream:
            payload = stream.read(MAX_AGENT_CREDENTIAL_BYTES + 1)
        if len(payload) > MAX_AGENT_CREDENTIAL_BYTES:
            return {}
        try:
            value = json.loads(payload)
        except (ValueError, RecursionError):
            return {}
        tokens = value.get("tokens") if isinstance(value, dict) else None
        return tokens if isinstance(tokens, dict) else {}

    source_tokens = read_tokens(source)
    if not source_tokens.get("refresh_token"):
        return False
    if source_tokens.get("refresh_token") == read_tokens(destination).get("refresh_token"):
        print("  Supplied Codex credential has the same refresh token as the target; retained target")
        return False
    codex_path = _tool_path(config, "codex")
    if not codex_path:
        print("  Codex is unavailable to renew the supplied credential; retained target")
        return False
    user_home = get_user_home(config.username)
    # Work under the user's home so a failed probe never touches live auth.
    with tempfile.TemporaryDirectory(prefix=".basaltwater-auth-recovery-", dir=user_home) as staged_home:
        staged_codex = os.path.join(staged_home, ".codex")
        os.mkdir(staged_codex, 0o700)
        staged_auth = os.path.join(staged_codex, "auth.json")
        shutil.copyfile(source, staged_auth)
        os.chmod(staged_auth, 0o600)
        _chown_path(config, staged_home)
        script = os.path.join(os.path.dirname(__file__), "service_tools", "codex_auth_maintenance.py")
        print("  Attempting renewal of the supplied Codex credential in private staging")
        result = _run_as_login_user(
            config.username, user_home,
            shlex.join(["/usr/bin/python3", script, "--home", staged_home, "--codex-path", codex_path]),
            check=False, capture_output=True,
        )
        _reject_symlinked_agent_destination(staged_auth)
        metadata = inspect_codex_auth_file(staged_auth)
        if (
            result.returncode != 0
            or metadata.get("status") != "current"
            or codex_auth_warning(metadata) is not None
        ):
            for line in (result.stdout or "").splitlines():
                print(f"  {line}")
            print("  Supplied Codex credential could not be renewed; retained target")
            return False
        # Reinspect the target in the ordinary atomic copy path, preserving a
        # target that became current while the candidate was being renewed.
        return _copy_secret_file(
            config, staged_auth, destination, "Codex", credential_tool="codex",
        )


def _configure_github_git_credentials(config: SetupConfig) -> None:
    """Wire Git HTTPS auth through the selected GitHub CLI host."""
    user_home = get_user_home(config.username)
    result = _run_as_login_user(
        config.username,
        user_home,
        'export PATH="$HOME/.opencode/bin:$HOME/.local/bin:$PATH" && '
        f'if gh auth status --hostname {shlex.quote(config.git_host)} >/dev/null 2>&1; then '
        f'gh auth setup-git --hostname {shlex.quote(config.git_host)} >/dev/null; '
        'else exit 2; fi',
        check=False,
        capture_output=True,
        login_shell=False,
    )
    if result.returncode == 0:
        print("  Configured git to use GitHub CLI credentials")
    elif result.returncode == 2:
        print("  GitHub CLI credentials are present, but gh auth status did not pass")
    else:
        print("  Warning: failed to configure git for GitHub CLI credentials")


def _git_identity_payload() -> dict[str, str]:
    """Load the validated controller identity without accepting Git config."""

    source = _payload_path(*_GIT_IDENTITY_PAYLOAD_PATH.split(os.path.sep))
    if not os.path.exists(source):
        return {}
    validate_filesystem_path(source, must_exist=True)
    if (
        os.path.islink(source)
        or not os.path.isfile(source)
        or os.path.getsize(source) > _MAX_GIT_IDENTITY_PAYLOAD_BYTES
    ):
        raise RuntimeError(f"Refusing unsafe Git identity payload: {source}")
    try:
        with open(source, encoding="utf-8") as file_obj:
            payload = json.load(file_obj)
    except (OSError, ValueError) as exc:
        raise RuntimeError("Could not read the Git identity payload") from exc
    if not isinstance(payload, dict) or not payload or not set(payload).issubset(
        {"name", "email"}
    ):
        raise RuntimeError("Git identity payload has invalid fields")

    identity: dict[str, str] = {}
    try:
        if "name" in payload:
            identity["name"] = validate_git_author_name(payload["name"])
        if "email" in payload:
            identity["email"] = validate_git_author_email(payload["email"])
    except (TypeError, ValueError) as exc:
        raise RuntimeError("Git identity payload has invalid values") from exc
    return identity


def _configured_git_identity_value(config: SetupConfig, key: str) -> str | None:
    """Read an effective target-user Git identity value from the home directory."""

    result = _run_as_login_user(
        config.username,
        get_user_home(config.username),
        f"git config --get {shlex.quote(key)}",
        check=False,
        capture_output=True,
        login_shell=False,
    )
    if result.returncode == 1:
        return None
    if result.returncode != 0:
        detail = command_error(result, "git config failed")
        raise RuntimeError(f"Could not inspect target Git identity: {detail}")
    value = (result.stdout or "").rstrip("\r\n")
    return value or None


def _github_git_identity(config: SetupConfig) -> dict[str, str]:
    """Derive a commit identity from the authenticated GitHub account."""

    result = _run_as_login_user(
        config.username,
        get_user_home(config.username),
        'export PATH="$HOME/.opencode/bin:$HOME/.local/bin:$PATH" && '
        f"gh api user --hostname {shlex.quote(config.git_host)}",
        check=False,
        capture_output=True,
        login_shell=False,
    )
    if result.returncode != 0:
        detail = command_error(result, "GitHub API request failed")
        raise RuntimeError(
            "Git credentials were copied, but a Git author identity could not be "
            f"resolved: {detail}"
        )
    try:
        payload = json.loads(result.stdout)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("GitHub returned invalid account identity data") from exc
    if not isinstance(payload, dict):
        raise RuntimeError("GitHub returned invalid account identity data")

    login = payload.get("login")
    account_id = payload.get("id")
    if not isinstance(login, str) or not validate_github_login(login):
        raise RuntimeError("GitHub did not return a valid account login")

    name = payload.get("name")
    try:
        validated_name = validate_git_author_name(name)
    except (TypeError, ValueError):
        validated_name = validate_git_author_name(login)

    email = payload.get("email")
    try:
        validated_email = validate_git_author_email(email)
    except (TypeError, ValueError):
        if (
            not isinstance(account_id, int)
            or isinstance(account_id, bool)
            or account_id <= 0
        ):
            raise RuntimeError(
                "GitHub did not return an email address or account ID for Git identity"
            )
        validated_email = validate_git_author_email(
            f"{account_id}+{login}@users.noreply.github.com"
        )
    return {"name": validated_name, "email": validated_email}


def _set_git_identity_value(config: SetupConfig, key: str, value: str) -> None:
    result = _run_as_login_user(
        config.username,
        get_user_home(config.username),
        f"git config --global {shlex.quote(key)} {shlex.quote(value)}",
        check=False,
        capture_output=True,
        login_shell=False,
    )
    if result.returncode != 0:
        detail = command_error(result, "git config failed")
        raise RuntimeError(f"Could not configure target Git identity: {detail}")


def _configure_git_identity(config: SetupConfig) -> None:
    """Apply explicit overrides, then seed missing public author fields."""

    overrides = {
        field: value for field, value in (
            ("name", config.git_author_name), ("email", config.git_author_email),
        ) if value is not None
    }
    if config.git_identity_source == "none" and not overrides:
        return

    existing = {
        "name": _configured_git_identity_value(config, "user.name"),
        "email": _configured_git_identity_value(config, "user.email"),
    }
    missing = [field for field, value in existing.items() if value is None or field in overrides]
    if not missing:
        print("  Existing Git author identity retained")
        return

    identity = _git_identity_payload() if config.git_identity_source != "none" else {}
    identity.update(overrides)
    if config.git_identity_source != "none" and any(field not in identity for field in missing):
        try:
            github_identity = _github_git_identity(config)
        except RuntimeError:
            github_identity = {}
        for field, value in github_identity.items():
            identity.setdefault(field, value)

    keys = {"name": "user.name", "email": "user.email"}
    for field in missing:
        if field in identity:
            _set_git_identity_value(config, keys[field], identity[field])
    if any(field not in identity for field in missing):
        print("  Git author identity is incomplete; set --git-name and --git-email or use Git & credentials in the web panel")
    else:
        print("  Configured Git author identity")


def configure_git_commit_identity(config: SetupConfig) -> None:
    """Apply explicit target-side identity settings without a controller payload."""
    if is_dry_run():
        print("  [DRY-RUN] Would configure Git commit name and email")
        return
    _configure_git_identity(config)


def _payload_host_entry(source: str, host: str) -> str:
    with open(source, encoding="utf-8") as file_obj:
        lines = file_obj.readlines()
    start = None
    for index, line in enumerate(lines):
        if line.startswith(f"{host}:") or line.startswith(f"'{host}':") or line.startswith(f'"{host}":'):
            start = index
            break
    if start is None:
        raise RuntimeError(f"Uploaded GitHub credentials have no entry for {host}")
    end = len(lines)
    for index in range(start + 1, len(lines)):
        if lines[index].strip() and not lines[index][0].isspace() and not lines[index].lstrip().startswith("#"):
            end = index
            break
    return "".join(lines[start:end])


def _merge_github_credentials(config: SetupConfig, source: str) -> bool:
    """Seed a missing selected host without replacing target-maintained auth."""
    user_home = get_user_home(config.username)
    destination = os.path.join(user_home, ".config", "gh", "hosts.yml")
    _reject_symlinked_agent_destination(os.path.dirname(destination))
    _ensure_agent_directory(os.path.dirname(destination))
    _chown_user_directory_chain(config, user_home, os.path.dirname(destination))
    new_entry = _payload_host_entry(source, config.git_host)
    existing = ""
    if os.path.lexists(destination):
        if os.path.islink(destination) or not os.path.isfile(destination):
            raise RuntimeError(f"Refusing unsafe GitHub credentials: {destination}")
        with open(destination, encoding="utf-8") as file_obj:
            existing = file_obj.read()

    lines = existing.splitlines(keepends=True)
    selected_host_present = any(
        line.startswith(f"{config.git_host}:")
        or line.startswith(f"'{config.git_host}':")
        or line.startswith(f'"{config.git_host}":')
        for line in lines
    )
    if selected_host_present:
        os.chmod(destination, 0o600)
        _chown_path(config, destination)
        print(
            "  Existing GitHub CLI credentials retained; setup seeds missing "
            "host credentials only"
        )
        return False

    merged = existing.rstrip("\n")
    if merged:
        merged += "\n"
    merged += new_entry

    descriptor, temporary = tempfile.mkstemp(
        dir=os.path.dirname(destination),
        prefix=".hosts.yml.",
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file_obj:
            file_obj.write(merged)
            file_obj.flush()
            os.fsync(file_obj.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, destination)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    _chown_path(config, destination)
    return True


def copy_agent_tooling_payload(config: SetupConfig) -> None:
    """Apply config, reconcile credentials, and remove the uploaded payload."""
    if not os.path.isdir(REMOTE_AGENT_PAYLOAD_DIR):
        print("  No agent configuration payload found")
        if config.git_author_name is not None or config.git_author_email is not None:
            configure_git_commit_identity(config)
        return

    if is_dry_run():
        print("  [DRY-RUN] Would apply agent config and reconcile credentials")
        return

    user_home = get_user_home(config.username)

    try:
        if config.install_codex:
            _copy_payload_directory(
                config,
                _payload_path("config", "codex"),
                os.path.join(user_home, ".codex"),
                "Codex",
            )

        if os.path.isfile(_payload_path("secrets", "codex", "auth.json")):
            _copy_secret_file(
                config,
                _payload_path("secrets", "codex", "auth.json"),
                os.path.join(user_home, ".codex", "auth.json"),
                "Codex",
                credential_tool="codex",
            )

        if config.install_claude:
            _copy_payload_directory(
                config,
                _payload_path("config", "claude"),
                os.path.join(user_home, ".claude"),
                "Claude Code",
            )

        if os.path.isfile(_payload_path("secrets", "claude", ".credentials.json")):
            _copy_secret_file(
                config,
                _payload_path("secrets", "claude", ".credentials.json"),
                os.path.join(user_home, ".claude", ".credentials.json"),
                "Claude Code",
            )

        if config.install_opencode:
            _copy_payload_directory(
                config,
                _payload_path("config", "opencode"),
                os.path.join(user_home, ".config", "opencode"),
                "OpenCode",
            )

        if os.path.isfile(_payload_path("secrets", "opencode", "auth.json")):
            data_dir = os.path.join(user_home, ".local", "share", "opencode")
            if os.path.lexists(os.path.join(data_dir, "opencode.db")):
                print("  Keeping existing OpenCode database. For OpenCode 2 sign-in, "
                      "run 'opencode auth login --standalone' as the target user.")
            else:
                _copy_secret_file(
                    config,
                    _payload_path("secrets", "opencode", "auth.json"),
                    os.path.join(data_dir, "auth.json"),
                    "OpenCode",
                )

        if config.install_gh:
            _copy_payload_directory(
                config,
                _payload_path("config", "gh"),
                os.path.join(user_home, ".config", "gh"),
                "GitHub CLI",
            )

        gh_credentials = _payload_path("secrets", "gh", "hosts.yml")
        if config.install_gh and os.path.isfile(gh_credentials):
            _merge_github_credentials(config, gh_credentials)
            _configure_github_git_credentials(config)
        if (
            config.git_identity_payload
            or config.git_author_name is not None
            or config.git_author_email is not None
            or (config.install_gh and os.path.isfile(os.path.join(user_home, ".config", "gh", "hosts.yml")))
        ):
            _configure_git_identity(config)
    finally:
        if os.path.isdir(REMOTE_AGENT_PAYLOAD_DIR):
            if os.path.islink(REMOTE_AGENT_PAYLOAD_DIR):
                os.unlink(REMOTE_AGENT_PAYLOAD_DIR)
            else:
                shutil.rmtree(REMOTE_AGENT_PAYLOAD_DIR)
            print("  Removed uploaded agent configuration payload")


def _give_agent_workspace(config: SetupConfig, path: str) -> None:
    """Create the repository directory and give the login user the way to it.

    Setup runs as root, and an earlier or interrupted run can leave directories
    that only root can open. Outside the home, an existing parent changes owner
    only when it is closed and holds nothing else. Files inside the repository
    directory keep their owner, which containers can depend on.
    """
    account = pwd.getpwnam(config.username)
    setup_uid = os.geteuid()
    home = get_user_home(config.username) + os.path.sep
    parts = path.strip(os.path.sep).split(os.path.sep)
    for depth in range(1, len(parts) + 1):
        current = os.path.sep + os.path.join(*parts[:depth])
        with directory_fd(os.path.dirname(current)) as holder:
            try:
                os.mkdir(parts[depth - 1], mode=0o700, dir_fd=holder)
                created = True
            except FileExistsError:
                created = False
        with directory_fd(current) as descriptor:
            info = os.fstat(descriptor)
            if info.st_uid != setup_uid or account.pw_uid == setup_uid:
                continue
            if created or current == path or current.startswith(home) or (
                not info.st_mode & 0o077 and set(os.listdir(descriptor)) <= set(parts[depth:depth + 1])
            ):
                os.fchown(descriptor, account.pw_uid, account.pw_gid)
                if not created:
                    print(f"  {current} now belongs to {account.pw_name}")


def prepare_agent_workspace(config: SetupConfig) -> None:
    """Create the repository directory, which a backup can name from the start."""
    home = get_user_home(config.username)
    path = config.agent_workspace or os.path.join(home, "repos")
    # Setup attaches network shares after this step.
    if check_path_on_smb_mount(path, config):
        return
    if is_dry_run():
        print(f"  [DRY-RUN] Would prepare {path} for {config.username}")
        return
    # A link that the user already made leads to a directory of their choice.
    if not os.path.lexists(path) or os.path.isdir(path) and os.path.realpath(path) == path:
        from common.storage_steps import assert_declared_storage_mount

        assert_declared_storage_mount(config, path)
        _give_agent_workspace(config, path)
    quoted = shlex.quote(path)
    if _run_as_login_user(config.username, home, f"test -d {quoted} -a -w {quoted} -a -x {quoted}",
                          check=False, login_shell=False).returncode:
        print(f"  ! {config.username} cannot create repositories in {path}. "
              "Check the owner and permissions of that directory and the ones above it")


def clone_agent_repositories(config: SetupConfig) -> None:
    """Clone requested HTTPS repositories as the target login user."""
    if not config.agent_repos:
        return
    repos_dir = config.agent_workspace or os.path.join(get_user_home(config.username), "repos")
    if is_dry_run():
        for git_url in config.agent_repos:
            print(f"  [DRY-RUN] Would clone {git_url} to {repos_dir}")
        return

    from common.storage_steps import assert_declared_storage_mount

    assert_declared_storage_mount(config, repos_dir)
    _reject_symlinked_agent_destination(repos_dir)
    _give_agent_workspace(config, repos_dir)
    github_warnings = set()
    for git_url in config.agent_repos:
        repo_name = git_url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
        destination = os.path.join(repos_dir, repo_name)
        _reject_symlinked_agent_destination(destination)
        if os.path.lexists(destination):
            if not os.path.isdir(destination):
                raise RuntimeError(f"Repository destination is not a directory: {destination}")
            result = _run_as_login_user(
                config.username,
                get_user_home(config.username),
                f"git -C {shlex.quote(destination)} remote get-url origin",
                check=False,
                capture_output=True,
                login_shell=False,
            )
            actual_url = (result.stdout or "").strip().rstrip("/").removesuffix(".git")
            expected_url = git_url.rstrip("/").removesuffix(".git")
            if result.returncode != 0 or actual_url != expected_url:
                raise RuntimeError(
                    f"Existing repository {destination} has a different origin; refusing to overwrite it"
                )
            print(f"  Repository already present: {destination}")
            continue

        if github_git_url(git_url):
            result = _run_as_login_user(
                config.username, get_user_home(config.username),
                github_clone_command(git_url, destination),
                check=False, capture_output=True, command_stdout_only=True,
                login_shell=False,
            )
            for warning in (result.stdout or "").splitlines():
                if warning not in github_warnings:
                    print(warning, file=sys.stderr)
                    github_warnings.add(warning)
        else:
            result = _run_as_login_user(
                config.username, get_user_home(config.username),
                f"GIT_TERMINAL_PROMPT=0 git clone -- {shlex.quote(git_url)} {shlex.quote(destination)}",
                check=False, capture_output=True,
                login_shell=False,
            )
        if result.returncode != 0:
            detail = command_error(result, "clone failed")
            raise RuntimeError(f"Failed to clone {git_url}: {detail}")
        print(f"  Cloned {git_url} to {destination}")


def reconcile_agent_storage(config: SetupConfig) -> None:
    """Apply conservative retention to existing coding-agent installations."""
    if not validate_username(config.username):
        raise ValueError(f"Invalid agent storage username: {config.username}")
    privileged = os.geteuid() == 0
    user_home = get_user_home(config.username)
    maintenance_script = os.path.join(
        os.path.dirname(__file__),
        "service_tools",
        "user_cache_launcher.py" if privileged else "user_cache_maintenance.py",
    )
    validate_filesystem_path(maintenance_script, must_exist=True)
    if os.path.islink(maintenance_script) or not os.path.isfile(maintenance_script):
        raise RuntimeError(
            f"Agent storage maintenance source is not a regular file: {maintenance_script}"
        )

    command = ["/usr/bin/python3"]
    if privileged:
        command.append("-I")
    command.append(maintenance_script)
    if privileged:
        command.extend(("--user", config.username))
    command.append("--agent-storage-only")
    if is_dry_run():
        command.append("--dry-run")
    if privileged:
        result = run(command, check=False, capture_output=True, timeout=60 * 60)
    else:
        result = _run_as_login_user(
            config.username,
            user_home,
            shlex.join(command),
            check=False,
            capture_output=True,
            login_shell=False,
        )
    output_parts = (result.stdout,) if result.returncode == 0 else (
        result.stdout,
        result.stderr,
    )
    output = "\n".join(part.strip() for part in output_parts if part.strip())
    if output:
        for line in output.splitlines():
            print(f"  {line}")
    if result.returncode != 0:
        print("  Warning: agent storage reconciliation reported a failure")
        return
    print("  ✓ Agent storage retention reconciled as the target user")
