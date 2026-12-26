"""Optional native game tooling and project Node versions on CachyOS."""

from __future__ import annotations

import os
from pathlib import Path
import pwd
import shutil
import stat

from lib.config import SetupConfig
from lib.node_runtime_ownership import runtime_directory
from lib.validation import validate_filesystem_path


# Arch packages include their development headers. Keep these aligned with
# Antistatic's pacman bootstrap; project scripts own version requirements.
GAME_DEV_MODULES = (
    "sdl3", "sdl3-image", "libpng", "freetype2", "harfbuzz", "vorbisfile", "libusb-1.0", "glew",
)
# Antistatic's bootstrap builds these into /usr/local with its own patch. Setup
# reports them and leaves Arch's packages out, which would hide a missing build.
PROJECT_BUILT_MODULES = ("sdl3-mixer",)
# Arch's pkg-config does not search /usr/local by default.
PROJECT_MODULE_SEARCH = "--with-path=/usr/local/lib/pkgconfig"
GAME_DEV_PACKAGES = (
    "cmake", "ninja", "python", "pkgconf", "sdl3", "sdl3_image", "libpng", "freetype2",
    "harfbuzz", "libvorbis", "libusb", "glew", "gdb", "ccache",
    # Development checks use distro tools; project SDK/formatter pins still
    # belong to the project. compiler-rt and llvm supply sanitizer runtimes
    # and symbolization rather than assuming the clang driver includes them.
    "clang", "compiler-rt", "llvm", "glslang", "strace", "valgrind",
    "xorg-server-xvfb", "xorg-xauth", "mesa-utils",
    # npm's project-pinned Electron supplies the executable, not these host
    # libraries. Do not replace it with a distro Electron or disable its sandbox.
    "gtk3", "nss", "alsa-lib", "libnotify", "libxss", "libxtst", "libdrm",
    "libxkbcommon", "xdg-utils",
)
GAME_DEV_COMMANDS = (
    "cc", "cmake", "ninja", "python", "pkg-config", "gdb", "ccache", "Xvfb",
    "xvfb-run", "xauth", "glxinfo", "clang", "clang-format", "clang-tidy",
    "llvm-symbolizer", "glslangValidator", "strace", "valgrind",
)


def nvm_script(home: Path) -> Path:
    """Validate the opt-in user installation before any setup changes."""
    root = home / ".nvm"
    configured = os.environ.get("NVM_DIR")
    if configured:
        validate_filesystem_path(configured)
        if Path(configured).resolve() != root.resolve():
            raise ValueError("Omit --node-versions and --update-nvm-npm to keep a custom NVM_DIR")
    validate_filesystem_path(str(root))
    for directory in (root, *root.parents):
        if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
            raise ValueError(f"Unsafe NVM directory: {directory}")
        if directory.is_relative_to(home) and directory.exists():
            info = directory.stat()
            if info.st_uid != os.getuid() or info.st_mode & 0o002:
                raise ValueError("NVM directories must be owned by you and not world-writable")
    script = root / "nvm.sh"
    if script.exists() or script.is_symlink():
        info = script.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o002:
            raise ValueError("NVM must use a regular nvm.sh owned by you and not world-writable")
    return script


def verify_node_versions(home: Path) -> None:
    from common.cachyos_steps import _user_run

    script = nvm_script(home)
    if not script.is_file():
        raise RuntimeError("User-local NVM missing; rerun setup with --node-versions")
    result = _user_run([
        "env", "NVM_DIR=" + str(script.parent), "/bin/bash", "--noprofile", "--norc", "-c",
        '. "$1" --no-use && nvm --version', "basaltwater-cachyos-nvm", str(script),
    ], home, cwd="/", capture_output=True, check=False, timeout=30)
    if result.returncode:
        raise RuntimeError("User-local NVM could not be loaded; repair ~/.nvm before rerunning setup")


def install_cachyos_node_versions(config: SetupConfig) -> None:
    """Install only NVM; Node versions and shell defaults remain explicit choices."""
    from common.cachyos_steps import _directory, _home, _tool_path, install_vendor_tool
    from lib.remote_utils import is_dry_run

    if config.dry_run or is_dry_run():
        print("  Would prepare user-local NVM without selecting Node or changing shell defaults")
        return
    home = _home(config)
    script = nvm_script(home)
    if not script.is_file():
        if script.parent.exists() and any(script.parent.iterdir()):
            raise ValueError("Existing ~/.nvm has no nvm.sh; repair it or move it aside explicitly")
        _directory(script.parent)
        # Do not inherit NODE_VERSION, NVM_SOURCE, alternate repositories, or
        # profile settings that can turn preparation into a runtime migration.
        environment = {
            "HOME": str(home), "PATH": _tool_path(home), "NVM_DIR": str(script.parent),
            "PROFILE": "/dev/null",
        }
        if install_vendor_tool("nvm", accept_vendor_channel=True, non_interactive=True,
                               environment=environment) != 0:
            raise RuntimeError("User-local NVM installation failed; rerun --node-versions after repair")
    verify_node_versions(home)
    print("  NVM ready; use basaltw node install from each project to install its pin")


def prepare_project_node_versions() -> Path:
    """Prepare NVM for an explicit project install without replaying host setup."""
    from lib.cachyos import preflight_cachyos

    account = pwd.getpwuid(os.getuid())
    config = SetupConfig(host="localhost", username=account.pw_name,
                         system_type="agent_cachyos", install_node_versions=True)
    preflight_cachyos(config, requires_sudo=False)
    print("Preparing user-local NVM for this project install")
    install_cachyos_node_versions(config)
    return nvm_script(Path(account.pw_dir))


def nvm_npm_runtime(home: Path, version: str) -> Path:
    """Resolve an existing default NVM runtime and check npm's managed paths."""
    runtime = runtime_directory(nvm_script(home).parent, version)
    bin_dir = runtime / "bin"
    npm_dir = runtime / "lib/node_modules/npm"
    for path in (bin_dir, runtime / "lib", npm_dir.parent, npm_dir, npm_dir / "bin"):
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise ValueError(f"Unsafe npm directory in NVM Node {version}: {path}")
    node = bin_dir / "node"
    if node.is_symlink() or not node.is_file() or not os.access(node, os.X_OK):
        raise ValueError(f"NVM Node {version} is not installed in ~/.nvm; use basaltw node install first")
    for name, target in (("npm", "npm-cli.js"), ("npx", "npx-cli.js")):
        executable = bin_dir / name
        if os.path.lexists(executable) and executable.resolve() != npm_dir / "bin" / target:
            raise ValueError(f"Unmanaged {name} entry in NVM Node {version}; inspect it before updating npm")
    return runtime


def update_cachyos_nvm_npm(config: SetupConfig) -> None:
    from common.cachyos_steps import _home
    from lib.node_runtime_ownership import runtime_lock
    from lib.node_toolchain import upgrade_nvm_npm
    from lib.package_update_errors import (
        classify_upstream_tool_failure,
        format_deferred_update_warning,
        record_deferred_update,
    )
    from lib.remote_utils import CommandExecutionError, CommandTimeoutError, is_dry_run, run

    if config.dry_run or is_dry_run() or not config.update_nvm_npm:
        return
    home = _home(config)
    root = nvm_script(home).parent
    with runtime_lock(root):
        runtime = nvm_npm_runtime(home, config.update_nvm_npm)
        try:
            version, updated = upgrade_nvm_npm(runtime, system_npm="/usr/bin/npm")
        except (CommandExecutionError, CommandTimeoutError) as exc:
            timed_out = isinstance(exc, CommandTimeoutError)
            output = exc.stderr or ""
            if isinstance(exc, CommandExecutionError) and exc.result is not None:
                output = "\n".join(part for part in (exc.result.stderr, exc.result.stdout) if part) or output
            failure = classify_upstream_tool_failure(
                "tool",
                f"NVM Node {config.update_nvm_npm} npm",
                output,
                None if timed_out else exc.returncode,
                timed_out=timed_out,
            )
            if failure is not None:
                # Confirm the existing NVM npm still works before deferring.
                probe = run(
                    [str(runtime / "bin/node"), str(runtime / "bin/npm"), "--version"],
                    check=False,
                    capture_output=True,
                    timeout=15,
                )
                if probe.returncode == 0 and (probe.stdout or "").strip():
                    record_deferred_update(
                        config,
                        scope="nvm_npm",
                        step=f"Updating npm for NVM Node {config.update_nvm_npm}",
                        failure=failure,
                    )
                    warning, guidance = format_deferred_update_warning(
                        failure,
                        continuing_detail="Continuing setup with existing NVM npm.",
                    )
                    print(warning, flush=True)
                    print(guidance, flush=True)
                    return
            raise
    action = "updated to" if updated else "already at"
    print(f"  NVM Node {config.update_nvm_npm}: npm {action} {version}")


def report_game_dev_readiness(config: SetupConfig) -> None:
    """Check commands and headers without launching graphics or repository code."""
    from common.cachyos_steps import _home, _tool_path, _user_run

    home = _home(config)
    for command in GAME_DEV_COMMANDS:
        if not shutil.which(command, path=_tool_path(home)):
            raise RuntimeError(f"Game development command missing: {command}; rerun --game-dev")
    for module in GAME_DEV_MODULES:
        result = _user_run(["pkg-config", "--modversion", module], home,
                           cwd="/", capture_output=True, check=False, timeout=15)
        if result.returncode:
            raise RuntimeError(f"Game development pkg-config module missing: {module}; "
                               "inspect PKG_CONFIG_PATH and rerun --game-dev")
    print("  Game development: commands and native modules available; run the project's doctor/build/tests")
    unbuilt = [module for module in PROJECT_BUILT_MODULES if _user_run(
        ["pkg-config", PROJECT_MODULE_SEARCH, "--modversion", module], home,
        cwd="/", capture_output=True, check=False, timeout=15).returncode]
    if unbuilt:
        print(f"  Project build still needed for {', '.join(unbuilt)}. In the Antistatic checkout run: "
              "basaltw node exec -- npm run bootstrap:linux (uses sudo)")
    print("  Graphics and Animator: verify game captures and project-pinned Electron in the KDE session")
