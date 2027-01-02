"""Batch safe, non-service Debian packages across an initial setup plan."""

from __future__ import annotations

import os
from collections.abc import Sequence

from lib.config import SetupConfig
from lib.machine_state import is_container
from lib.maintenance_defaults import APT_LOCK_OPTIONS
from lib.privilege_setup import broker_enabled
from lib.remote_utils import ProbeError, file_contains, is_dry_run, is_package_installed, missing_packages, run
from lib.software_requests import (
    AV_TOOL_PACKAGES,
    GL_TOOL_PACKAGES,
    JUPYTERLAB_PACKAGES,
    SOFTWARE_PROFILES,
)
from lib.types import StepFunc


_CLI_SHELLCHECK_PROFILES = frozenset({
    "agent_vm",
    "agent_vm_lite",
    "agent_code_vm",
    "agent_workstation",
    "server_dev",
    "workstation_dev",
    "pc_dev",
})
_DPKG_NONINTERACTIVE_OPTIONS = (
    "-o", "Dpkg::Options::=--force-confdef",
    "-o", "Dpkg::Options::=--force-confold",
)
_SESSION_RUNTIME_PACKAGES = (
    "wmctrl",
    "xdg-utils",
    "python3-tk",
    "python3-gi",
    "gir1.2-gtk-3.0",
    "gir1.2-atspi-2.0",
    "at-spi2-core",
)
_DEBIAN_MEDIA_APP_PACKAGES = (
    ("install_inkscape", "inkscape"),
    ("install_gimp", "gimp"),
    ("install_krita", "krita"),
    ("install_audacity", "audacity"),
    ("install_musescore", "musescore3"),
    ("install_shotcut", "shotcut"),
)


def _planned_step_packages(
    config: SetupConfig,
    steps: Sequence[tuple[str, StepFunc]],
) -> tuple[list[tuple[str, tuple[str, ...]]], list[tuple[str, tuple[str, ...]]]]:
    """Return safe standard and no-recommends Debian packages grouped by step.

    Only pure non-daemon utilities, libraries, and desktop applications from
    configured Debian repositories are included. Daemons, backports/third-party
    packages, and packages whose prior installation alters step reload or
    migration logic stay in their owning steps.
    """
    from common.common_steps import CLI_TOOL_PACKAGES, CONTROL_PLANE_PACKAGES, DATA_ANALYSIS_PACKAGES

    standard: list[tuple[str, tuple[str, ...]]] = []
    no_recommends: list[tuple[str, tuple[str, ...]]] = []
    seen_steps: set[tuple[str, str]] = set()

    for _name, func in steps:
        key = (getattr(func, "__module__", ""), getattr(func, "__name__", ""))
        if key in seen_steps:
            continue
        seen_steps.add(key)
        step_id = f"{key[0]}.{key[1]}"

        if key == ("common.common_steps", "ensure_sudo_installed"):
            standard.append((step_id, ("sudo",)))
        elif key == ("common.common_steps", "configure_locale"):
            if not file_contains("/etc/environment", "LANG=en_US.UTF-8"):
                standard.append((step_id, ("locales",)))
        elif key == ("common.common_steps", "install_cli_tools"):
            packages = CLI_TOOL_PACKAGES
            if config.system_type in _CLI_SHELLCHECK_PROFILES:
                packages = (*packages, "shellcheck")
            standard.append((step_id, packages))
        elif key == ("common.common_steps", "install_control_plane_tools"):
            standard.append((step_id, CONTROL_PLANE_PACKAGES))
        elif key == ("common.common_steps", "install_go"):
            standard.append((step_id, ("curl", "wget")))
        elif key == ("common.common_steps", "install_node"):
            standard.append((step_id, ("curl", "libstdc++6", "libatomic1")))
        elif key == ("common.common_steps", "install_python"):
            standard.append((step_id, ("python3", "python3-venv", "curl")))
        elif key == ("common.common_steps", "install_data_analysis_tools"):
            standard.append((step_id, DATA_ANALYSIS_PACKAGES))
        elif key == ("common.common_steps", "install_jupyterlab"):
            no_recommends.append((step_id, JUPYTERLAB_PACKAGES))
        elif key == ("common.common_steps", "install_av_tools"):
            standard.append((step_id, AV_TOOL_PACKAGES))
        elif key == ("common.common_steps", "install_gl_tools"):
            standard.append((step_id, GL_TOOL_PACKAGES))
        elif key == ("common.godot_steps", "install_godot"):
            godot_packages = ["curl", "ca-certificates", "libfontconfig1"]
            if "web" in (config.godot_bundles or ()):
                godot_packages.extend(("openssl", "libnss3-tools"))
            standard.append((step_id, tuple(godot_packages)))
        elif key == ("common.agent_steps", "install_github_cli"):
            standard.append((step_id, ("ca-certificates", "curl", "gpg")))
        elif key == ("common.agent_steps", "install_git_for_agent_repositories"):
            standard.append((step_id, ("git",)))
        elif key == ("common.agent_steps", "install_git_lfs_for_agent_repositories"):
            standard.append((step_id, ("git-lfs",)))
        elif key[0] == "common.agent_steps" and key[1] in {
            "install_codex",
            "install_claude",
            "install_opencode",
            "install_antigravity",
        }:
            standard.append((step_id, ("ca-certificates", "curl", "bash")))
        elif key == ("common.t3code_steps", "install_t3code_web"):
            t3_packages = ["dbus-user-session", "build-essential", "python3"]
            if config.device_pairing_providers:
                t3_packages.append("qrencode")
            if config.publish_t3_https:
                t3_packages.extend(("openssl", "libnss3-tools"))
            standard.append((step_id, tuple(t3_packages)))
        elif key == ("common.web_panel_steps", "configure_web_panel"):
            if config.web_panel_port is not None and not config.disable_web_panel:
                panel_packages: list[str] = []
                if config.t3_panel_pairing:
                    panel_packages.append("qrencode")
                if config.enable_ssl:
                    panel_packages.append("openssl")
                    if config.system_type != "server_proxmox":
                        panel_packages.append("libnss3-tools")
                if panel_packages:
                    standard.append((step_id, tuple(panel_packages)))
        elif key == ("common.browser_automation_steps", "install_browser_automation"):
            standard.append((step_id, ("ca-certificates", "libstdc++6", "libatomic1")))
        elif key == ("common.privilege_broker_steps", "configure_privilege_broker"):
            if broker_enabled(config) and config.system_type in SOFTWARE_PROFILES:
                standard.append((step_id, ("python3-apt", "gpg", "openssh-client")))
        elif key == ("common.storage_use_steps", "configure_storage_uses"):
            standard.append((step_id, ("rsync",)))
        elif key == ("common.agent_security_steps", "configure_claude_security_policy"):
            if config.harden_agent:
                no_recommends.append((step_id, ("bubblewrap", "socat")))
        elif key == ("desktop.desktop_environment_steps", "install_smbclient"):
            # gvfs-backends can pull in the wsdd daemon through Recommends.
            standard.append((step_id, ("cifs-utils", "smbclient")))
        elif key == ("desktop.xrdp_steps", "install_xrdp"):
            no_recommends.append((step_id, _SESSION_RUNTIME_PACKAGES))
        elif key == ("desktop.apps_steps", "install_remmina"):
            standard.append((step_id, ("remmina", "remmina-plugin-rdp", "remmina-plugin-vnc")))
        elif key == ("desktop.apps_steps", "install_editor"):
            if config.editor == "geany":
                standard.append((step_id, ("geany",)))
            elif config.editor == "vscode":
                standard.append((step_id, ("ca-certificates", "wget", "gpg")))
        elif key == ("desktop.apps_steps", "install_office_apps"):
            if config.install_office and not config.use_flatpak:
                standard.append((step_id, ("libreoffice",)))
        elif key == ("desktop.apps_steps", "install_media_apps"):
            media = tuple(
                package
                for field, package in _DEBIAN_MEDIA_APP_PACKAGES
                if getattr(config, field, False)
            )
            if media:
                no_recommends.append((step_id, media))
        elif key == ("desktop.browser_steps", "install_browser"):
            use_flatpak = bool(config.use_flatpak) and not is_container()
            browsers = config.browsers or ([config.browser] if config.browser else [])
            browser_packages: list[str] = []
            if "firefox" in browsers and not use_flatpak:
                if not is_package_installed("firefox"):
                    browser_packages.append("firefox-esr")
                no_recommends.append((step_id, ("webext-ublock-origin-firefox",)))
            for browser in ("chromium", "lynx"):
                if browser in browsers:
                    browser_packages.append(browser)
            if browser_packages:
                standard.append((step_id, tuple(browser_packages)))
        elif key == ("plugins.post_setup", "configure_storage_operations"):
            storage_packages: list[str] = []
            if config.sync_specs or config.backup_specs:
                storage_packages.append("rsync")
            if config.scrub_specs:
                storage_packages.append("par2")
            if storage_packages:
                standard.append((step_id, tuple(storage_packages)))

    return standard, no_recommends


def _preinstall_group(
    step_packages: Sequence[tuple[str, tuple[str, ...]]],
    *,
    recommends: bool,
) -> None:
    """Install missing packages in one APT call when multiple steps benefit."""
    ordered = list(dict.fromkeys(package for _step, packages in step_packages for package in packages))
    if not ordered:
        return
    missing = missing_packages(ordered)
    if not missing:
        return
    missing_set = set(missing)
    contributing_steps = sum(
        1 for _step, packages in step_packages if missing_set.intersection(packages)
    )
    if contributing_steps < 2:
        return

    label = "planned" if recommends else "planned minimal"
    print(f"  Batch-installing {len(missing)} {label} packages across {contributing_steps} setup steps...", flush=True)
    command = [
        "apt-get",
        *APT_LOCK_OPTIONS,
        "install",
        "-y",
        "-qq",
        "--no-remove",
        *_DPKG_NONINTERACTIVE_OPTIONS,
        *(("--no-install-recommends",) if not recommends else ()),
        *missing,
    ]
    env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
    result = run(command, check=False, env=env)
    if result.returncode != 0:
        print(
            "  ℹ Batched package pre-install exited unsuccessfully; "
            "each setup step will handle its own required packages",
            flush=True,
        )


def preinstall_planned_packages(
    config: SetupConfig,
    steps: Sequence[tuple[str, StepFunc]],
) -> None:
    """Pre-install shared non-service Debian packages in batched APT calls.

    Failure is non-fatal here: every individual setup step retains its own
    package installation, verification, and error reporting.
    """
    if is_dry_run() or config.dry_run or config.custom_steps:
        return
    try:
        standard, no_recommends = _planned_step_packages(config, steps)
        _preinstall_group(standard, recommends=True)
        _preinstall_group(no_recommends, recommends=False)
    except (OSError, ProbeError) as exc:
        print(
            f"  ℹ Batched package pre-install interrupted ({type(exc).__name__}); "
            "each setup step will handle its own required packages",
            flush=True,
        )
