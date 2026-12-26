"""Ubuntu WSL preflight and small userspace package baseline."""

from __future__ import annotations

import os
import platform
import pwd
from pathlib import Path
import shutil

from lib.agent.skill_metadata import UNIVERSAL_SKILLS
from lib.config import SetupConfig
from lib.machine_state import detect_machine_type
from lib.maintenance_defaults import (
    APT_DPKG_OPTIONS, APT_LOCK_OPTIONS, APT_UPDATE_OPTIONS, APT_UPGRADE_SAFETY_OPTIONS,
)
from lib.package_update_errors import (
    PackageUpdateFailure,
    classify_apt_failure,
    format_deferred_update_warning,
    record_deferred_update,
)
from lib.remote_utils import CommandTimeoutError, is_dry_run, missing_packages, run
from lib.validators import validate_username


_WSL_BASE_PACKAGES = (
    "ca-certificates", "curl", "git", "git-lfs", "python3", "python3-venv",
    "build-essential", "unzip", "ripgrep", "sudo",
)


WSL_SKILL_NAMES = (
    "basaltwater-wsl-workspace",
    *UNIVERSAL_SKILLS,
    "basaltwater-project-adoption",
)


def install_wsl_agent_skills(config: SetupConfig) -> None:
    """Install Linux-user guidance without claiming Debian VM capabilities."""
    if is_dry_run():
        print("  [DRY-RUN] Would install managed WSL agent skills")
        return
    from common.agent_steps import install_managed_agent_skills

    install_managed_agent_skills(config.username, config.selected_agent_tools(), WSL_SKILL_NAMES)


def preflight_wsl(config: SetupConfig) -> None:
    if config.system_type != "server_wsl" or config.machine_type != "wsl":
        raise ValueError("server_wsl requires the wsl machine type")
    if not validate_username(config.username) or config.username == "root":
        raise ValueError("server_wsl requires an existing non-root Ubuntu user")
    if config.host not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("server_wsl setup runs inside the selected local distribution")
    if any((config.web_interfaces, config.t3code_desktop, config.enable_rdp,
            config.storage_mounts, config.swap_files, config.swap_devices,
            config.enable_ssl, config.enable_cloudflare)):
        raise ValueError("server_wsl does not support desktop, web, VM storage, or Linux swap options")
    if config.is_build_server or config.enable_webhook_builds or config.enable_github_runner:
        raise ValueError("Use the Windows/WSL job runner; the Linux webhook profile is not qualified in WSL")
    if is_dry_run():
        return
    release = platform.freedesktop_os_release()
    if release.get("ID") != "ubuntu" or detect_machine_type() != "wsl":
        raise ValueError("server_wsl requires Ubuntu running in WSL 2")
    if os.geteuid() != 0:
        raise ValueError("Run Ubuntu setup as root through wsl.exe --user root")
    try:
        pwd.getpwnam(config.username)
    except KeyError as exc:
        raise ValueError("Create the requested Ubuntu user before setup") from exc
    if Path("/proc/1/comm").read_text(encoding="utf-8").strip() != "systemd":
        raise ValueError("Enable systemd in /etc/wsl.conf and restart this distribution")


def install_wsl_base(config: SetupConfig) -> None:
    if is_dry_run():
        return
    step_name = "Updating Ubuntu packages, installing build prerequisites, and pruning obsolete APT downloads"
    env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
    install_options = ["-y", "-qq", *APT_LOCK_OPTIONS, *APT_DPKG_OPTIONS, *APT_UPGRADE_SAFETY_OPTIONS]

    def _defer_or_fail(failure: PackageUpdateFailure) -> None:
        missing = missing_packages(_WSL_BASE_PACKAGES)
        if failure.recoverable and not missing:
            record_deferred_update(config, scope="system_packages", step=step_name, failure=failure)
            warning, guidance = format_deferred_update_warning(
                failure,
                continuing_detail="Required Ubuntu WSL base packages are already installed; continuing setup.",
            )
            print(warning, flush=True)
            print(guidance, flush=True)
            return
        if missing:
            raise RuntimeError(
                f"{failure.summary}. Required WSL packages are missing ({', '.join(missing)}). {failure.guidance}"
            )
        raise RuntimeError(f"{failure.summary}. {failure.guidance}")

    try:
        update_result = run(["apt-get", "update", "-qq", *APT_UPDATE_OPTIONS], env=env, check=False, tee_output=True)
    except CommandTimeoutError:
        _defer_or_fail(PackageUpdateFailure(
            manager="apt",
            category="mirror_network",
            upstream=True,
            recoverable=True,
            summary="Ubuntu APT package list update timed out waiting for mirrors or network",
            guidance="Check DNS, network connectivity, and configured Ubuntu mirrors, then rerun apt-get update && apt-get upgrade.",
        ))
        return
    update_rc = getattr(update_result, "returncode", 0)
    if isinstance(update_rc, int) and update_rc != 0:
        combined = "\n".join(
            part for part in (getattr(update_result, "stderr", "") or "", getattr(update_result, "stdout", "") or "")
            if part
        )
        _defer_or_fail(classify_apt_failure(combined, update_rc))
        return

    try:
        upgrade_result = run(
            ["apt-get", "upgrade", "--with-new-pkgs", *install_options],
            env=env,
            check=False,
            tee_output=True,
        )
    except CommandTimeoutError:
        _defer_or_fail(PackageUpdateFailure(
            manager="apt",
            category="mirror_network",
            upstream=True,
            recoverable=True,
            summary="Ubuntu APT package upgrade timed out waiting for mirrors or network",
            guidance="Check DNS, network connectivity, and configured Ubuntu mirrors, then rerun apt-get upgrade.",
        ))
        return
    upgrade_rc = getattr(upgrade_result, "returncode", 0)
    if isinstance(upgrade_rc, int) and upgrade_rc != 0:
        combined = "\n".join(
            part for part in (getattr(upgrade_result, "stderr", "") or "", getattr(upgrade_result, "stdout", "") or "")
            if part
        )
        _defer_or_fail(classify_apt_failure(combined, upgrade_rc))
        return

    run(["apt-get", "install", *install_options, *_WSL_BASE_PACKAGES], env=env)
    run(["apt-get", "autoclean", "-qq", *APT_LOCK_OPTIONS], env=env)


def report_wsl_readiness(config: SetupConfig) -> None:
    commands = ("git", "rg", "python3")
    missing = [name for name in commands if not shutil.which(name)]
    if not is_dry_run():
        if missing:
            raise RuntimeError(f"Missing WSL tools: {', '.join(missing)}")
        if Path("/run/reboot-required").is_file():
            print("  Ubuntu WSL requires a distribution restart. Finish active work, then stop and start this distribution.")
    print(f"  Ubuntu WSL tools ready for {config.username}")
