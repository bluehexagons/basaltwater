"""Package and coding-tool setup for an existing CachyOS desktop."""

from __future__ import annotations

from functools import partial
import os
from pathlib import Path
import pwd
import re
import shlex
import shutil
import stat
from subprocess import CompletedProcess
import sys
from typing import Any

from common.agent_steps import install_managed_agent_skills
from lib.agent.skill_bundles import BASE_AGENT_SKILL_NAMES, BROWSER_AGENT_SKILL_NAMES
from lib.antigravity import DISABLE_AUTO_UPDATE, parse_version as parse_antigravity_version
from lib.atomic_io import write_text_atomic
from lib.agent.storage import codex_update_supported
from lib.agent.skill_metadata import UNIVERSAL_SKILLS
from lib.command_results import command_error
from lib.config import SetupConfig
from lib.github_api import github_git_url
from lib.github_clone import clone_github_repository
from lib.maintenance_defaults import CLEANUP_COMMAND_TIMEOUT_SECONDS
from lib.cachyos_pacman_fallback import (
    can_retry_with_mirror_fallback,
    retry_pacman_upgrade_with_fallback,
)
from lib.package_update_errors import (
    PackageUpdateFailure,
    classify_pacman_failure,
    format_deferred_update_warning,
    has_deferred_update,
    record_deferred_update,
    strip_pacman_sync_db_stderr,
    untranslated_environment,
)
from lib.remote_utils import CommandTimeoutError, is_dry_run, run
from lib.validation import validate_arch_package_name, validate_filesystem_path
from lib.vendor_installer import install as install_vendor_tool


CACHYOS_SKILLS = (
    "basaltwater-cachyos-workstation", "basaltwater-cachyos-workspace",
    "basaltwater-cachyos-desktop",
    *UNIVERSAL_SKILLS,
    "basaltwater-project-adoption",
)
CACHYOS_T3_SKILL = "basaltwater-cachyos-t3code"
CACHYOS_BASELINE_COMMANDS = ("git", "rg", "vim", "shellcheck")
T3_SERVICE = "basaltwater-cachyos-t3.service"
_MARKER = "# Managed by basaltwater CachyOS setup"

CACHYOS_DESKTOP_PACKAGES = (
    ("install_obs", "obs", "obs-studio"),
    ("install_blender", "blender", "blender"),
    ("install_kdenlive", "kdenlive", "kdenlive"),
    ("install_krita", "krita", "krita"),
    ("install_inkscape", "inkscape", "inkscape"),
    ("install_scribus", "scribus", "scribus"),
    ("install_audacity", "audacity", "audacity"),
    ("install_musescore", "mscore", "musescore"),
    ("install_ardour", "ardour", "ardour"),
    ("install_lmms", "lmms", "lmms"),
    ("install_freecad", "freecad", "freecad"),
    ("install_kicad", "kicad", "kicad"),
    ("install_shotcut", "shotcut", "shotcut"),
    ("install_gimp", "gimp", "gimp"),
    ("install_remmina", "remmina", "remmina"),
    ("install_etcher", "etcher", "etcher-bin"),
)
CACHYOS_SYSADMIN_PACKAGES = (
    ("nmap", "nmap"),
    ("tcpdump", "tcpdump"),
    ("dig", "bind"),
    ("virt-manager", "virt-manager"),
    ("wireshark", "wireshark-qt"),
)
CACHYOS_AUTOMATION_PACKAGES = (
    "python-gobject", "at-spi2-core", "gstreamer", "gst-plugins-base",
    "gst-plugin-pipewire", "gtk3", "libxkbcommon", "libkscreen",
)
CACHYOS_AV_PACKAGES = (
    ("ffmpeg", "ffmpeg"), ("ffprobe", "ffmpeg"),
    ("magick", "imagemagick"), ("exiftool", "perl-image-exiftool"),
)
CACHYOS_AV_COMMANDS = tuple(command for command, _ in CACHYOS_AV_PACKAGES)
CACHYOS_AUDIO_PACKAGES = ("sox", "alsa-utils", "libpulse")
# PipeWire/WirePlumber belong to the existing KDE installation. Check their
# clients without installing/replacing audio servers or changing user routing.
CACHYOS_AUDIO_COMMANDS = (
    "sox", "soxi", "aplay", "arecord", "amidi", "aconnect", "aseqdump",
    "pactl", "paplay", "parecord", "pw-cli", "pw-dump", "pw-top",
    "pw-play", "pw-record", "wpctl",
)
CACHYOS_GL_COMMANDS = ("glxinfo", "vulkaninfo", "apitrace")
CACHYOS_REMMINA_PACKAGES = ("freerdp", "libvncserver", "spice-gtk", "gtk-vnc", "libsecret")


def desktop_automation_requested(config: SetupConfig) -> bool:
    """Include prerequisites for graphical tools outside the desktop package table."""
    return any(getattr(config, field) for field, _, _ in CACHYOS_DESKTOP_PACKAGES) or any((
        config.install_godot, config.install_material_maker,
        config.install_moonlight, config.install_sysadmin_tools, config.install_game_dev,
    ))


def _home(config: SetupConfig) -> Path:
    return Path(pwd.getpwnam(config.username).pw_dir)


def _user_unit_path(home: Path) -> Path:
    """Resolve T3's effective user-unit path without creating directories."""
    configured = os.environ.get("XDG_CONFIG_HOME", "")
    validate_filesystem_path(configured or str(home / ".config"))
    root = Path(configured) if configured else home / ".config"
    if not root.is_absolute() or ".." in root.parts:
        raise ValueError("T3 XDG_CONFIG_HOME must be an absolute path without parent traversal")
    directory = root / "systemd/user"
    owned = {root, root / "systemd", directory}
    for path in reversed((directory, *directory.parents)):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(info.st_mode) or (path in owned and info.st_uid != os.getuid()):
            raise ValueError(f"Unsafe T3 user-unit directory (type or ownership): {path}")
    unit = directory / T3_SERVICE
    try:
        info = unit.lstat()
    except FileNotFoundError:
        return unit
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError(f"Unsafe T3 user-unit file (type or ownership): {unit}")
    return unit


def _tool_path(home: Path) -> str:
    return os.pathsep.join((str(home / ".local/bin"), str(home / ".opencode/bin"),
                           os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")))


def _user_run(command: list[str], home: Path, **kwargs: Any) -> CompletedProcess[str]:
    if not kwargs.get("tee_output"):
        kwargs.setdefault("input_data", "")
    return run(
        [
            "env",
            "PATH=" + _tool_path(home),
            "CODEX_NON_INTERACTIVE=1",
            "CI=1",
            "NONINTERACTIVE=1",
            "NON_INTERACTIVE=1",
            "GIT_TERMINAL_PROMPT=0",
            "npm_config_yes=true",
            "NPM_CONFIG_YES=true",
            "COREPACK_ENABLE_NETWORK=0",
            "COREPACK_ENABLE_PROJECT_SPEC=0",
            *command,
        ],
        **kwargs,
    )


def _directory(path: Path) -> None:
    validate_filesystem_path(str(path))
    if not path.is_absolute():
        raise ValueError(f"Expected absolute directory: {path}")
    # Work as the human user, and don't replace or traverse symlinked managed
    # destinations. Existing permissions and contents are retained.
    for parent in reversed((path, *path.parents)):
        if parent.is_symlink():
            raise ValueError(f"Refusing symlinked managed directory: {parent}")
        if parent.exists() and not parent.is_dir():
            raise ValueError(f"Expected directory: {parent}")
    path.mkdir(parents=True, exist_ok=True)


def _write_managed(path: Path, content: str, *, mode: int = 0o644) -> bool:
    _directory(path.parent)
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"Refusing unsafe managed file: {path}")
    previous = path.read_text() if path.exists() else None
    if previous is not None and _MARKER not in previous:
        raise ValueError(f"Refusing to overwrite unmanaged file: {path}")
    if previous == content:
        return False
    write_text_atomic(str(path), content, mode=mode)
    return True


def configure_cachyos_shell(home: str, shell: str) -> None:
    """Add a small PATH fragment, retaining the desktop user's shell configuration."""
    root = Path(home)
    _directory(root / ".local/bin")
    if shell == "fish":
        _write_managed(root / ".config/fish/conf.d/basaltwater-cachyos.fish",
                       f'{_MARKER}\nfish_add_path --path "$HOME/.local/bin" "$HOME/.opencode/bin"\n')
        return
    if shell not in {"bash", "zsh"}:
        print(f"Add {root / '.local/bin'} and {root / '.opencode/bin'} to your {shell} PATH")
        return
    fragment = root / ".config/basaltwater/cachyos-path.sh"
    _write_managed(fragment, f'{_MARKER}\nexport PATH="$HOME/.local/bin:$HOME/.opencode/bin:$PATH"\n')
    rc = root / (".bashrc" if shell == "bash" else ".zshrc")
    if rc.is_symlink() or (rc.exists() and not rc.is_file()):
        raise ValueError(f"Refusing unsafe shell configuration: {rc}")
    source = f". {shlex.quote(str(fragment))}"
    previous = rc.read_text() if rc.exists() else ""
    if source not in previous.splitlines():
        with rc.open("a") as handle:
            handle.write(f"\n{_MARKER}\n{source}\n")


def installed_package_names() -> set[str]:
    # A targeted pacman -Q returns 1 both for a missing name and for database
    # failures. Query the local inventory once so query failure stays distinct.
    result = run(["pacman", "-Qq"], check=False, capture_output=True, timeout=30)
    unexpected_stderr = strip_pacman_sync_db_stderr(result.stderr or "")
    if result.returncode or unexpected_stderr or not result.stdout:
        raise RuntimeError("Could not read the installed pacman package list. Inspect pacman -Qq and rerun setup.")
    return set(result.stdout.splitlines())


def install_missing_packages(
    packages: list[str],
    *,
    upgrade_deferred: bool = False,
) -> None:
    """Install missing packages from the current sync database and verify them."""
    packages = list(dict.fromkeys(validate_arch_package_name(name) for name in packages))
    if is_dry_run():
        print("  [DRY-RUN] Would check and install missing pacman packages")
        return
    if not packages:
        return
    installed = installed_package_names()
    missing = [package for package in packages if package not in installed]
    if not missing:
        print("  Requested system packages already installed")
        return
    if upgrade_deferred:
        raise RuntimeError(
            "CachyOS system upgrade was deferred, so missing system packages cannot be "
            f"installed safely without risking a partial upgrade: {', '.join(missing)}. "
            "Resolve the pacman error above, run sudo pacman -Syu, and rerun setup."
        )
    command = ["pacman", "-S", "--needed", "--noconfirm", "--", *missing]
    needs_sudo = os.geteuid() != 0
    if needs_sudo:
        command.insert(0, "sudo")
    result = run(command, check=False, interactive=needs_sudo)
    if result.returncode:
        raise RuntimeError(
            "Package installation failed. If pacman reported 'Could not resolve host', "
            "check DNS and access to the configured mirror (for example, with "
            "`getent hosts archlinux.cachyos.org`). Resolve the pacman error, "
            "update CachyOS through its normal full-system update workflow if needed, "
            "then rerun setup. Basaltwater uses the configured DNS and mirrors."
        )
    installed = installed_package_names()
    missing = [package for package in packages if package not in installed]
    if missing:
        raise RuntimeError(
            f"Pacman finished, but requested packages are missing: {', '.join(missing)}. "
            "Review the pacman output and package exclusions before rerunning setup."
        )


def required_cachyos_packages(config: SetupConfig) -> list[str]:
    """Native packages required by setup even if an equivalent tool is on PATH."""
    from common.cachyos_firewall import firewall_requested

    packages = ["ca-certificates", "curl", "git", "ripgrep", "base-devel", "pacman-contrib"]
    if firewall_requested(config):
        packages.append("ufw")
    if config.install_node or config.update_nvm_npm:
        # A user-local npm on PATH cannot satisfy the native package selection.
        packages.append("npm")
    if config.install_audio_tools:
        packages.extend(CACHYOS_AUDIO_PACKAGES)
    if config.install_game_dev:
        from common.cachyos_development import GAME_DEV_PACKAGES

        packages.extend(GAME_DEV_PACKAGES)
    if config.install_sunshine:
        packages.extend(("sunshine", "libva-utils", "libkscreen"))
    if config.install_moonlight:
        packages.append("moonlight-qt")
    if config.install_gaming:
        packages.extend(("cachyos-gaming-meta", "cachyos-gaming-applications"))
    for field, _command, package in CACHYOS_DESKTOP_PACKAGES:
        if getattr(config, field):
            packages.append(package)
    if desktop_automation_requested(config):
        packages.extend(CACHYOS_AUTOMATION_PACKAGES)
    if config.install_remmina:
        packages.extend(CACHYOS_REMMINA_PACKAGES)
    if config.install_blender:
        packages.append("libdecor")  # Native Wayland window decorations.
    if config.install_steamcmd:
        # Resolve these during package installation, after the full repo upgrade.
        packages.extend(("lib32-glibc", "lib32-gcc-libs"))
    if config.install_sysadmin_tools:
        packages.extend(package for _command, package in CACHYOS_SYSADMIN_PACKAGES)
    if config.web_interfaces:
        packages.append("python")  # node-gyp builds
    return list(dict.fromkeys(packages))


def cachyos_packages(config: SetupConfig) -> list[str]:
    """Add package fallbacks only for commands absent from the desktop user's PATH."""
    packages = required_cachyos_packages(config)
    tool_path = _tool_path(_home(config))
    commands = [("vim", "vim"), ("shellcheck", "shellcheck")]
    if config.install_gh:
        commands.append(("gh", "github-cli"))
    if config.install_node:
        commands += [("node", "nodejs"), ("pnpm", "pnpm")]
    if config.install_python:
        commands += [("python", "python"), ("uv", "uv")]
    if config.install_go:
        commands += [("go", "go")]
    if config.install_git_lfs:
        commands += [("git-lfs", "git-lfs")]
    if config.install_godot:
        commands += [("godot", "godot")]
    if config.install_av_tools:
        commands.extend(CACHYOS_AV_PACKAGES)
    if config.install_gl_tools:
        commands += [("glxinfo", "mesa-utils"), ("vulkaninfo", "vulkan-tools"), ("apitrace", "apitrace")]
    packages.extend(package for command, package in commands if not shutil.which(command, path=tool_path))
    return list(dict.fromkeys(packages))


def report_cachyos_host_health(config: SetupConfig) -> None:
    """Observe host readiness before any package changes; never repair the OS."""
    from lib.cachyos_doctor import _probe
    from lib.cachyos_health import collect_host_health

    for name, state, reason in collect_host_health(_probe, os.getuid(), home=_home(config)):
        marker = "⚠ " if state == "failed" else ""
        print(f"  {marker}{name}: {state} — {reason}")


def update_weekly_cleanup(config: SetupConfig) -> None:
    """Update the root-owned weekly cleanup only where this account enabled it."""
    if config.dry_run or is_dry_run():
        print("  [DRY-RUN] Would update the weekly cleanup if this account has enabled it")
        return
    from lib.cachyos_doctor import _probe
    from lib.cachyos_health import weekly_cleanup_enabled, weekly_cleanup_installer

    if not weekly_cleanup_enabled(_probe, os.getuid()):
        print("  Weekly cleanup is not enabled for this account; nothing to update")
        return
    command = weekly_cleanup_installer(Path(__file__).resolve().parent.parent)
    if command is None:
        print("  Weekly cleanup already matches this Basaltwater source")
        return
    try:
        updated = run(command, check=False, interactive=True,
                      timeout=CLEANUP_COMMAND_TIMEOUT_SECONDS).returncode == 0
    except CommandTimeoutError:
        updated = False
    # The installer replaces the copy in one step, so a failure keeps the old one.
    print("  Weekly cleanup updated" if updated else
          "  ⚠ Weekly cleanup was not updated and keeps its previous version. Retry with: " + shlex.join(command))


def _defer_cachyos_upgrade(
    config: SetupConfig,
    step_name: str,
    failure: PackageUpdateFailure,
) -> None:
    record_deferred_update(config, scope="system_packages", step=step_name, failure=failure)
    warning, guidance = format_deferred_update_warning(
        failure,
        continuing_detail=(
            "Continuing setup with existing system packages; "
            "missing system packages and AUR changes must wait for a successful full upgrade."
        ),
    )
    print(warning, flush=True)
    print(guidance, flush=True)


def upgrade_cachyos_packages(config: SetupConfig) -> None:
    if config.dry_run or is_dry_run():
        return
    step_name = "Updating CachyOS system packages (pacman -Syu)"
    failure: PackageUpdateFailure | None = None
    try:
        result = run(
            ["sudo", "pacman", "-Syu", "--noconfirm"],
            interactive=True,
            tee_output=True,
            check=False,
            env=untranslated_environment(),
        )
    except CommandTimeoutError:
        failure = PackageUpdateFailure(
            manager="pacman",
            category="mirror_network",
            upstream=True,
            recoverable=True,
            summary="CachyOS system upgrade timed out waiting for mirrors or network",
            guidance="Check network connectivity and mirrors (for example with sudo cachyos-rate-mirrors), then run sudo pacman -Syu.",
        )
    else:
        if result.returncode:
            combined = "\n".join(part for part in (result.stderr, result.stdout) if part)
            failure = classify_pacman_failure(combined, result.returncode)

    if failure is not None:
        if not failure.recoverable:
            raise RuntimeError(f"{failure.summary}. {failure.guidance}")
        if can_retry_with_mirror_fallback(failure):
            retry_result, selection = retry_pacman_upgrade_with_fallback(failure, noconfirm=True)
            if retry_result is not None and retry_result.returncode == 0:
                skipped = ", ".join(selection.skipped_hosts) if selection else "broken primary mirror"
                chosen = (
                    ", ".join(
                        selection.fallback_hosts
                        or tuple(dict.fromkeys(selection.selected_hosts.values()))
                    )
                    if selection and (selection.fallback_hosts or selection.selected_hosts)
                    else "alternate configured mirror"
                )
                print(
                    f"  ⚠ Bypassed unhealthy pacman mirror(s) ({skipped}) using temporary "
                    f"fallback {chosen}; /etc/pacman.conf and /etc/pacman.d/* were not modified.",
                    flush=True,
                )
                failure = None
            elif retry_result is not None:
                retry_combined = "\n".join(
                    part for part in (retry_result.stderr, retry_result.stdout) if part
                )
                retry_failure = classify_pacman_failure(retry_combined, retry_result.returncode)
                if not retry_failure.recoverable:
                    raise RuntimeError(f"{retry_failure.summary}. {retry_failure.guidance}")
                failure = retry_failure
        if failure is not None:
            _defer_cachyos_upgrade(config, step_name, failure)
            return

    # A rolling upgrade can remove the standard library of the running Python.
    # Stop before later setup steps import modules from a replaced runtime.
    restart_message = "CachyOS packages were upgraded. Rerun setup with the updated Python interpreter."
    try:
        version = run(
            [sys.executable, "-I", "-S", "-c", "import sys; print('%d.%d' % sys.version_info[:2])"],
            capture_output=True, check=False, timeout=15,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(restart_message) from exc
    if version.returncode or version.stdout.strip() != f"{sys.version_info.major}.{sys.version_info.minor}":
        raise RuntimeError(restart_message)


def install_cachyos_packages(config: SetupConfig) -> None:
    if has_deferred_update(config, "system_packages"):
        install_missing_packages(cachyos_packages(config), upgrade_deferred=True)
    else:
        install_missing_packages(cachyos_packages(config))
    if config.install_git_lfs:
        configure_cachyos_git_lfs(config)


def configure_cachyos_desktop_control(config: SetupConfig) -> None:
    """Make human state controls reachable even when the portal helper is off."""
    if config.dry_run or is_dry_run():
        print("  [DRY-RUN] Would add Agent Desktop Control to the KDE application menu")
        return
    source = str(Path(__file__).resolve().parents[1])
    validate_filesystem_path(source, must_exist=True)
    # Desktop string values use their own escapes; Exec has no interpolated path.
    working_directory = source.replace("\\", "\\\\").replace(" ", "\\s")
    _write_managed(_home(config) / ".local/share/applications/basaltwater-desktop-control.desktop",
                   "[Desktop Entry]\n" + _MARKER + "\nType=Application\n"
                   "Name=Agent Desktop Control\nComment=Choose agent access or take control of the desktop\n"
                   "Exec=/usr/bin/python3 -m desktop.native_handoff\n"
                   f"Path={working_directory}\nIcon=input-mouse\nTerminal=false\nCategories=System;\n")


_LFS_FILTERS = {
    "filter.lfs.clean": "git-lfs clean -- %f",
    "filter.lfs.smudge": "git-lfs smudge -- %f",
    "filter.lfs.process": "git-lfs filter-process",
    "filter.lfs.required": "true",
}


def _git_config_values(home: Path, key: str) -> list[str]:
    # Query outside a project so repository-local settings cannot mask a
    # missing user default. Honor existing system and user configuration.
    result = _user_run(["git", "config", "--get-all", key], home,
                       cwd="/", capture_output=True, check=False, timeout=15)
    if result.returncode not in (0, 1):
        raise RuntimeError("Cannot read Git configuration; inspect git config locally")
    return result.stdout.splitlines() if result.returncode == 0 else []


def configure_cachyos_git_lfs(config: SetupConfig) -> None:
    """Fill missing LFS defaults without replacing filters or repository hooks."""
    home = _home(config)
    for key, default in _LFS_FILTERS.items():
        if not _git_config_values(home, key):
            _user_run(["git", "config", "--global", "--add", key, default], home,
                      cwd="/", capture_output=True, timeout=15)
    print("  Git LFS filters configured; existing values and repository hooks retained")


def install_cachyos_agents(config: SetupConfig) -> None:
    home = _home(config)
    from lib.agent.cli import agent_install_environment, update_agent_tools
    from lib.opencode_version import opencode_version

    for tool in config.selected_agent_tools():
        if tool == "gh":
            continue
        command = "agy" if tool == "antigravity" else tool
        executable = shutil.which(command, path=_tool_path(home))
        if executable:
            if tool == "antigravity":
                print(f"  Keeping existing Antigravity CLI ({executable})")
                continue
            try:
                managed = os.path.commonpath(
                    (os.path.realpath(executable), os.path.realpath(home))
                ) == os.path.realpath(home)
            except ValueError:
                managed = False
            if tool == "codex" and not codex_update_supported(str(home), executable):
                managed = False
            if not managed:
                print(f"  Keeping externally managed {tool} ({executable})")
                continue
            if tool == "opencode" and executable == str(home / ".opencode/bin/opencode"):
                probe = _user_run([executable, "--version"], home, capture_output=True, timeout=20)
                version = opencode_version(probe.stdout or "")
                if not version:
                    raise RuntimeError("OpenCode version check failed before update")
                if version[0] == 1:
                    if install_vendor_tool(tool, accept_vendor_channel=True, non_interactive=True,
                                           environment=agent_install_environment(str(home))) != 0:
                        raise RuntimeError("OpenCode 2 installation failed before context setup")
                    continue
            print(f"  Updating existing {tool} (vendor checks may take a while)")
            results = update_agent_tools([tool], home=str(home))
            failed = [result for result in results if result.get("status") == "failed"]
            if failed:
                entry = failed[0]
                reason = entry.get("failure")
                still_usable = (
                    bool(entry.get("after_version"))
                    and not entry.get("rollback_failure")
                    and (
                        entry.get("rollback") is True
                        or (
                            reason in {"download_error", "updater_exit"}
                            and entry.get("after_version") == entry.get("before_version")
                        )
                    )
                    and reason in {"download_error", "updater_exit", "post_update_verification"}
                )
                if still_usable:
                    failure = PackageUpdateFailure(
                        manager="agent",
                        category=str(reason),
                        upstream=reason in {"download_error", "updater_exit"},
                        recoverable=True,
                        summary=f"Upstream update failed for {tool} ({reason}); kept existing working version",
                        guidance=f"Inspect the private agent update record and retry `basaltw agent update --tool {tool}` later.",
                    )
                    record_deferred_update(
                        config,
                        scope=f"agent:{tool}",
                        step="Installing or updating coding agents for the current user",
                        failure=failure,
                    )
                    warning, guidance = format_deferred_update_warning(
                        failure,
                        continuing_detail="Continuing setup and remaining tool updates.",
                    )
                    print(warning, flush=True)
                    print(guidance, flush=True)
                    continue
                raise RuntimeError(
                    f"{tool} update failed; inspect its private agent update record"
                )
            continue
        if tool == "antigravity" and os.path.lexists(home / ".local/bin/agy"):
            raise RuntimeError("Antigravity CLI cannot run from ~/.local/bin/agy; inspect the existing entry")
        if install_vendor_tool(
            tool,
            accept_vendor_channel=True,
            non_interactive=True,
            environment=agent_install_environment(str(home)),
        ) != 0:
            raise RuntimeError(f"{tool} installer failed")
        if not shutil.which(command, path=_tool_path(home)):
            raise RuntimeError(f"{tool} installer finished without an executable on the user PATH")


def prepare_cachyos_workspace(config: SetupConfig) -> None:
    home = _home(config)
    workspace = Path(config.agent_workspace) if config.agent_workspace else home / "repos"
    _directory(workspace)
    validate_filesystem_path(str(workspace), must_exist=True, check_writable=True)
    for repository in config.agent_repos or []:
        destination = workspace / repository.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
        if destination.exists() or destination.is_symlink():
            if destination.is_symlink() or not destination.is_dir():
                raise ValueError(f"Refusing unsafe repository destination: {destination}")
            result = _user_run(["git", "-C", str(destination), "rev-parse", "--show-toplevel"],
                               home, capture_output=True, check=False)
            if result.returncode or Path(result.stdout.strip()).resolve() != destination.resolve():
                raise ValueError(f"Existing destination is not a repository root: {destination}")
            result = _user_run(["git", "-C", str(destination), "remote", "get-url", "origin"],
                               home, capture_output=True, check=False)
            actual_url = result.stdout.strip().rstrip("/").removesuffix(".git")
            expected_url = repository.rstrip("/").removesuffix(".git")
            if result.returncode or actual_url != expected_url:
                raise ValueError(f"Existing repository has a different origin: {destination}")
            validate_filesystem_path(str(destination), must_exist=True, check_writable=True)
            result = _user_run(["git", "-C", str(destination), "rev-parse", "--absolute-git-dir"],
                               home, capture_output=True)
            validate_filesystem_path(result.stdout.strip(), must_exist=True, check_writable=True)
            print(f"  Keeping existing repository path: {destination}")
            continue
        if github_git_url(repository):
            result = clone_github_repository(repository, str(destination), partial(_user_run, home=home))
            if result.returncode:
                detail = command_error(result, "clone failed")
                raise RuntimeError(f"Failed to clone {repository}: {detail}")
        else:
            _user_run(["git", "clone", "--", repository, str(destination)], home)


def configure_cachyos_agent_context(config: SetupConfig) -> None:
    """Fill missing user settings without writing system-wide Codex policy."""
    from common.agent_context_steps import configure_agent_context_defaults

    configure_agent_context_defaults(config)


def install_cachyos_skills(config: SetupConfig) -> None:
    home = _home(config)
    unit = _user_unit_path(home)
    existing_t3 = unit.is_file() and not unit.is_symlink() and _MARKER in unit.read_text()
    desktop = home / ".local/share/basaltwater/cachyos-t3/desktop-mode"
    existing_desktop = desktop.is_file() and not desktop.is_symlink() and desktop.read_text() == _MARKER + "\n"
    names = CACHYOS_SKILLS + ((CACHYOS_T3_SKILL, "basaltwater-t3-preview-testing") if (
        config.web_interfaces or config.t3code_desktop or existing_t3 or existing_desktop
    ) else ())
    install_managed_agent_skills(
        config.username, config.selected_agent_tools(), names,
        reconcile_skill_names=(
            *BASE_AGENT_SKILL_NAMES, *BROWSER_AGENT_SKILL_NAMES, CACHYOS_T3_SKILL,
            "basaltwater-desktop", "basaltwater-t3code", "basaltwater-web-gateway",
            "basaltwater-godot-web",
        ),
    )


def install_cachyos_t3(config: SetupConfig) -> None:
    from common.cachyos_t3 import install

    install(config)


def install_cachyos_t3_desktop(config: SetupConfig) -> None:
    from common.cachyos_t3 import install_desktop

    install_desktop(config)


def _verify_command_version(command: str, executable: str, home: Path) -> bool:
    argv = [executable, "version" if command == "go" else "--version"]
    environment = {**os.environ, DISABLE_AUTO_UPDATE: "true"} if command == "agy" else None
    try:
        result = _user_run(argv, home, cwd="/", capture_output=True, check=False, timeout=30, env=environment)
    except CommandTimeoutError:
        detail = "timed out after 30 seconds"
    except OSError as exc:
        detail = f"could not start, OS error {exc.errno}"
    else:
        if result.returncode == 0:
            if command == "agy":
                version = parse_antigravity_version(result.stdout, result.stderr)
                if version is None:
                    raise RuntimeError(f"Antigravity CLI reported no recognizable version at {executable}")
                print(f"  Antigravity CLI available at {executable} ({version}); sign in with agy")
                return True
            print(f"  {command}: executable verified")
            return True
        detail = f"exit status {result.returncode}"
        # Retain the loader's library name without copying arbitrary tool output.
        missing_library = re.search(
            r": error while loading shared libraries: ([A-Za-z0-9_.+-]+): "
            r"cannot open shared object file: No such file or directory\b",
            result.stderr or "",
        )
        if missing_library:
            detail += f", missing shared library {missing_library[1]}"
    if command == "agy":
        raise RuntimeError(f"Antigravity CLI version check failed at {executable} ({detail})")
    print(f"  WARNING: {command} failed its version check ({detail}). "
          f"Run `{shlex.join(argv)}` locally for details.")
    return False


def _account_check(command: list[str], home: Path, *, cwd: str, timeout: int) -> bool:
    """An unavailable identity or login probe is advisory. Keep output private."""
    try:
        result = _user_run(command, home, cwd=cwd, capture_output=True, check=False, timeout=timeout)
    except OSError:
        return False
    return result.returncode == 0


def report_cachyos_readiness(config: SetupConfig) -> None:
    from common.cachyos_software import report_software_readiness

    report_software_readiness(config)
    home = _home(config)
    from common.cachyos_development import report_game_dev_readiness, verify_node_versions

    if config.install_game_dev:
        report_game_dev_readiness(config)
    if config.install_node_versions:
        verify_node_versions(home)
    commands = [
        *CACHYOS_BASELINE_COMMANDS,
        *("agy" if tool == "antigravity" else tool for tool in config.selected_agent_tools()),
    ]
    for enabled, selected_commands in (
        (config.install_node, ("node", "npm", "pnpm")),
        (config.install_python, ("python", "uv")),
        (config.install_go, ("go",)),
        (config.install_git_lfs, ("git-lfs",)),
        (config.install_godot, ("godot",)),
    ):
        if enabled:
            commands.extend(selected_commands)
    verified = {}
    for command in commands:
        executable = shutil.which(command, path=_tool_path(home))
        if executable is None:
            raise RuntimeError(f"Requested command missing: {command}")
        if _verify_command_version(command, executable, home):
            verified[command] = executable
    if "git" in verified:
        if not _account_check([verified["git"], "var", "GIT_AUTHOR_IDENT"], home, cwd="/", timeout=15):
            print("  WARNING: Default Git author identity unavailable; commits may fail. "
                  "Configure user.name and user.email with git config --global, or set "
                  "them per repository. Provider login does not configure commit identity.")
        else:
            print("  Git author identity: available outside a project; repository overrides may differ")
    if config.install_git_lfs and "git" in verified:
        for key in _LFS_FILTERS:
            values = _git_config_values(home, key)
            # Git uses the last value for these scalar settings. An empty
            # user override must not be masked by a populated system default.
            if not values or not values[-1].strip():
                raise RuntimeError("Git LFS filters are incomplete; inspect git config "
                                   "and resolve empty overrides before rerunning --git-lfs")
        print("  Git LFS: filters present; custom filters and remote transfers require a project test")
    for enabled, commands in (
        (config.install_av_tools, CACHYOS_AV_COMMANDS),
        (config.install_audio_tools, CACHYOS_AUDIO_COMMANDS),
        (config.install_gl_tools, CACHYOS_GL_COMMANDS),
    ):
        if enabled:
            for command in commands:
                if not shutil.which(command, path=_tool_path(home)):
                    raise RuntimeError(f"Requested command missing: {command}")
                print(f"  {command}: available; media/GPU behavior requires a project test")
    for enabled, command, package in (
        (config.install_sunshine, "sunshine", "sunshine"),
        (config.install_moonlight, "moonlight", "moonlight-qt"),
    ):
        if enabled:
            if not shutil.which(command, path=_tool_path(home)):
                raise RuntimeError(f"Requested command missing: {command}")
            print(f"  {command}: native CachyOS package available ({package})")
    if config.install_gaming:
        print(
            "  CachyOS gaming bundle: native gaming libraries, launchers, and tools requested; "
            "verify the intended GPU and games interactively"
        )
    for field, command, package in CACHYOS_DESKTOP_PACKAGES:
        enabled = getattr(config, field)
        if enabled:
            if not shutil.which(command, path=_tool_path(home)):
                raise RuntimeError(f"Requested command missing: {command}")
            print(f"  {command}: native CachyOS package available ({package})")
    if config.install_sysadmin_tools:
        for command, package in CACHYOS_SYSADMIN_PACKAGES:
            if not shutil.which(command, path=_tool_path(home)):
                raise RuntimeError(f"Requested command missing: {command}")
            print(f"  {command}: native CachyOS package available ({package})")
        print(
            "  Sysadmin tools do not enable libvirt, grant packet-capture access, "
            "or change network policy"
        )
    if config.install_codex and "codex" in verified:
        if _account_check([verified["codex"], "login", "status"], home, cwd=str(home), timeout=30):
            print("  Codex: local login available; provider access still requires a real task")
        else:
            print("  WARNING: Codex login/configuration check failed; run `codex login status` locally, "
                  "then `codex login` if needed. Existing credentials were retained.")
    print("  Provider authentication: use each provider's local login; existing credentials retained")
    print("  KDE automation: opt in with basaltw desktop --native start and approve the portal dialog")
    print("  Managed Playwright: not installed")


def reconcile_cachyos_user_cache(config: SetupConfig) -> None:
    """Run target-user cache maintenance during setup on hosts without timers."""
    from common.setup_maintenance import run_user_cache_maintenance
    from lib.agent.storage import cleanup_t3_rotated_logs
    from lib.maintenance_defaults import T3_ROTATED_LOG_MAX_BYTES, T3_ROTATED_LOG_MAX_AGE_DAYS
    if config.dry_run or is_dry_run():
        print("  [DRY-RUN] Would reconcile developer caches and rotated T3 logs")
        return

    if not run_user_cache_maintenance(config):
        raise RuntimeError("Coding tools were installed, but user cache maintenance is incomplete. "
                           "Resolve the reported cleanup error and rerun setup; "
                           "this profile has no automatic cache retry timer.")
    home = _home(config)
    logs = cleanup_t3_rotated_logs(
        str(home), os.getuid(), dry_run=False,
        max_bytes=T3_ROTATED_LOG_MAX_BYTES, max_age_days=T3_ROTATED_LOG_MAX_AGE_DAYS,
        base_dir=str(home / ".local/share/basaltwater/cachyos-t3/data"),
    )
    if logs.errors:
        raise RuntimeError("Managed T3 web log cleanup incomplete: " + "; ".join(logs.errors))
    print(f"  Managed T3 web logs: removed {len(logs.removed)} numbered rotations; current logs and data retained")


def save_cachyos_setup(config: SetupConfig) -> None:
    """Record the selection only after every preceding setup step succeeds."""
    from lib.cachyos_refresh import save_successful_setup

    save_successful_setup(config)
