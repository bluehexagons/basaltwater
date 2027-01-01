"""Common built-in capability plugin definitions and step helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Mapping

from lib.plugin_registry import PluginDefinition

if TYPE_CHECKING:
    from lib.config import SetupConfig
    from lib.types import StepFunc


PLUGIN = PluginDefinition(
    name="common",
    module=__name__,
    plugin_kind="capability",
    dependencies=("core",),
    custom_steps=(
        "install_go",
        "install_node",
        "install_python",
        "ensure_python_alias",
        "install_godot",
        "install_godot_bundles",
        "install_publishing_tools",
        "configure_auto_update_publishing",
        "install_github_cli",
        "install_codex",
        "configure_codex_auth_maintenance",
        "run_codex_auth_maintenance",
        "install_claude",
        "install_opencode",
        "install_antigravity",
        "update_managed_agent_tools",
        "install_agent_cli_launcher",
        "install_agent_workflow_skills",
        "configure_agent_task_worker",
        "install_t3code_web",
        "configure_web_panel",
        "configure_privilege_broker",
        "reconcile_agent_storage",
        "copy_agent_tooling_payload",
        "configure_codex_security_policy",
        "configure_claude_security_policy",
        "configure_agent_context_defaults",
        "install_browser_automation",
        "install_git_for_agent_repositories",
        "configure_git_https_credentials",
        "install_git_lfs_for_agent_repositories",
        "clone_agent_repositories",
        "prepare_agent_workspace",
        "configure_auto_update_uv",
        "configure_auto_update_godot",
        "update_and_upgrade_packages",
        "check_debian_package_sources",
        "ensure_sudo_installed",
        "configure_locale",
        "configure_ipv4_preference",
        "configure_system_hostname",
        "configure_mdns",
        "configure_static_network",
        "setup_user",
        "configure_agent_user_security",
        "generate_ssh_key",
        "configure_time_sync",
        "install_cli_tools",
        "install_control_plane_tools",
        "check_restart_required",
        "configure_auto_update_gogs",
        "install_mail_utils",
        "configure_swap",
        "install_apt_packages",
        "configure_podman_ipv4",
        "install_flatpak_packages",
    ),
    custom_step_provider="plugins.common:get_custom_step_functions",
)


def get_common_steps(config: SetupConfig) -> list[tuple[str, StepFunc]]:
    """Return the shared foundation steps for built-in setup flows."""

    from common.steps import (
        configure_ipv4_preference,
        configure_locale,
        configure_system_hostname,
        configure_swap,
        configure_time_sync,
        ensure_sudo_installed,
        generate_ssh_key,
        setup_user,
        update_and_upgrade_packages,
    )
    from security.steps import create_remoteusers_group
    from common.setup_maintenance import prepare_kernel_restart_hook
    from common.storage_steps import setup_vm_storage
    from common.agent_security_steps import configure_agent_user_security
    from lib.vm_storage import has_home_mount

    storage_step = (
        [("Preparing VM data storage", setup_vm_storage)]
        if config.storage_mounts
        else []
    )
    extra_storage_step: list[tuple[str, StepFunc]] = []
    if config.storage_uses is not None:
        from common.storage_use_steps import configure_storage_uses

        # Before any tool is installed, so downloads go straight to the data disk.
        extra_storage_step = [("Placing caches and artifacts on data disks", configure_storage_uses)]
    steps: list[tuple[str, StepFunc]] = [
        ("Updating and upgrading packages", update_and_upgrade_packages),
        ("Ensuring sudo is installed", ensure_sudo_installed),
        ("Configuring UTF-8 locale", configure_locale),
        ("Configuring IPv4 preference", configure_ipv4_preference),
        ("Creating remoteusers group", create_remoteusers_group),
        *(storage_step if has_home_mount(config) else []),
        ("Setting up user", setup_user),
        *(storage_step if not has_home_mount(config) else []),
        *extra_storage_step,
        ("Configuring agent user security", configure_agent_user_security),
        ("Generating SSH key for user", generate_ssh_key),
        ("Configuring time synchronization", configure_time_sync),
        ("Configuring swap", configure_swap),
    ]
    if config.system_hostname:
        steps.insert(4, ("Configuring system hostname", configure_system_hostname))
    if config.machine_type == "unprivileged":
        from common.lxc_steps import configure_lxc_mount_compatibility

        steps.insert(1, ("Configuring LXC mount compatibility", configure_lxc_mount_compatibility))
    else:
        steps.insert(0, ("Preparing kernel restart tracking", prepare_kernel_restart_hook))
    return steps


def get_cli_steps() -> list[tuple[str, StepFunc]]:
    """Return the shared CLI-tool steps for built-in setup flows."""

    from common.steps import install_cli_tools

    return [("Installing CLI tools", install_cli_tools)]


def extend_control_plane_steps(config: SetupConfig, steps: list[tuple[str, StepFunc]]) -> None:
    """Append the administrator-tool bundle for infrastructure control hosts."""

    if not config.include_control_plane_tools:
        return

    from common.steps import install_control_plane_tools

    steps.append(
        ("Installing control-plane administrator tools", install_control_plane_tools)
    )


def get_final_steps(config: SetupConfig) -> list[tuple[str, StepFunc]]:
    """Return the standard final verification steps for built-in setup flows."""

    from common.setup_maintenance import run_setup_maintenance
    from common.storage_maintenance_steps import configure_storage_maintenance
    from common.game_development_steps import record_game_development_selection
    from common.steps import (
        check_restart_required,
        configure_static_network,
        ensure_python_alias,
    )

    steps: list[tuple[str, StepFunc]] = []
    if config.static_ipv4 or config.static_ipv6:
        steps.append(("Staging static network configuration", configure_static_network))
    steps.append(("Ensuring python command alias", ensure_python_alias))
    steps.append(("Reconciling native game development selection", record_game_development_selection))
    steps.append(("Running setup maintenance", run_setup_maintenance))
    steps.append(("Configuring host storage maintenance", configure_storage_maintenance))
    steps.append(("Checking if restart required", check_restart_required))
    return steps


def extend_runtime_steps(config: SetupConfig, steps: list[tuple[str, StepFunc]]) -> None:
    """Append optional language-runtime steps in the established order."""

    from common.steps import (
        configure_auto_update_uv,
        install_av_tools,
        install_data_analysis_tools,
        install_gl_tools,
        install_go,
        install_node,
        install_python,
    )
    from web.steps import configure_auto_update_node

    if config.install_go:
        steps.append(("Installing Go (latest version)", install_go))
    if config.install_node:
        steps.append(("Installing Node.js (nvm + latest LTS + PNPM)", install_node))
        steps.append(("Configuring Node.js auto-update", configure_auto_update_node))
    if config.install_python:
        steps.append(("Installing Python tooling (aliases + uv)", install_python))
        steps.append(("Configuring uv auto-update", configure_auto_update_uv))
    if config.install_data_analysis_tools:
        steps.append(("Installing data-analysis tools", install_data_analysis_tools))
    if config.install_jupyterlab:
        from common.common_steps import install_jupyterlab
        steps.append(("Installing JupyterLab", install_jupyterlab))
    if config.install_av_tools:
        steps.append(("Installing image, audio, and video tools", install_av_tools))
    if config.install_gl_tools:
        steps.append(("Installing OpenGL tools", install_gl_tools))
    if config.install_game_dev:
        from common.game_development_steps import install_game_development

        steps.append(("Installing native game and Animator development prerequisites", install_game_development))
    if config.install_godot:
        from common.godot_steps import (
            configure_auto_update_godot,
            install_godot,
            install_godot_bundles,
        )

        steps.append(("Installing Godot Engine (latest stable)", install_godot))
        if config.godot_bundles:
            bundle_names = ", ".join(config.godot_bundles)
            steps.append(
                (f"Installing Godot bundles ({bundle_names})", install_godot_bundles)
            )
        steps.append(("Configuring Godot auto-update", configure_auto_update_godot))
    if config.publishing_tools:
        from common.publishing_steps import configure_auto_update_publishing, install_publishing_tools

        steps.append(("Installing independent publishing tools", install_publishing_tools))
        steps.append(("Configuring publishing tool auto-update", configure_auto_update_publishing))
    if config.publishing_storage is not None:
        from common.publishing_steps import configure_publishing_storage

        steps.append(("Configuring publishing archive storage", configure_publishing_storage))


def extend_package_steps(config: SetupConfig, steps: list[tuple[str, StepFunc]]) -> None:
    """Append optional package-install and notification steps."""

    from common.steps import (
        configure_mdns,
        install_apt_packages,
        install_flatpak_packages,
        install_mail_utils,
    )

    if config.apt_packages:
        steps.append(("Installing custom apt packages", install_apt_packages))

    if config.podman_ipv4_only is not None:
        from common.podman_network_steps import configure_podman_ipv4

        steps.append(("Configuring Podman pasta networking", configure_podman_ipv4))

    if config.install_blender:
        from desktop.steps import configure_auto_update_blender, install_blender, preflight_blender

        steps.insert(0, ("Checking Blender support", preflight_blender))
        steps.append(("Installing Blender (latest stable)", install_blender))
        steps.append(("Configuring Blender auto-update", configure_auto_update_blender))

    from plugins.desktop import extend_desktop_media_steps

    extend_desktop_media_steps(config, steps)

    if config.enable_mdns or config.clear_mdns:
        steps.append(("Configuring mDNS hostname discovery", configure_mdns))

    if config.flatpak_packages:
        steps.append(("Installing custom flatpak packages", install_flatpak_packages))

    if config.notify_specs:
        from common.notification_retry import configure_notification_retry
        steps.append(("Installing mail utilities for notifications", install_mail_utils))
        steps.append(("Scheduling notification retries", configure_notification_retry))


def extend_agent_steps(config: SetupConfig, steps: list[tuple[str, StepFunc]]) -> None:
    """Append optional agent tooling and target-side workspace steps."""

    from common.agent_steps import (
        copy_agent_tooling_payload,
        clone_agent_repositories,
        prepare_agent_workspace,
        configure_codex_auth_maintenance,
        configure_git_commit_identity,
        run_codex_auth_maintenance,
        install_agent_cli_launcher,
        install_agent_workflow_skills,
        install_git_for_agent_repositories,
        install_git_lfs_for_agent_repositories,
        install_claude,
        install_codex,
        install_github_cli,
        install_opencode,
        install_antigravity,
        reconcile_agent_storage,
        update_managed_agent_tools,
    )
    from common.agent_security_steps import (
        configure_claude_security_policy,
        configure_codex_security_policy,
    )
    from common.agent_context_steps import configure_agent_context_defaults
    from common.agent_session_steps import configure_secret_service, configure_t3_power
    from common.t3code_steps import disable_t3code_web, install_t3code_web, remove_device_pairing
    from lib.agent.skill_bundles import SKILL_AGENT_TOOLS

    if config.has_agent_features():
        steps.append(
            ("Installing agent VM management command", install_agent_cli_launcher)
        )

    if config.install_gh:
        steps.append(("Installing GitHub CLI", install_github_cli))

    if config.install_codex:
        steps.append(("Installing Codex CLI", install_codex))

    if config.install_claude:
        steps.append(("Installing Claude Code", install_claude))

    if config.install_opencode:
        steps.append(("Installing OpenCode", install_opencode))

    if config.install_antigravity:
        if config.antigravity_keyring:
            steps.append(("Checking desktop Secret Service for Antigravity", configure_secret_service))
        steps.append(("Installing Google Antigravity CLI", install_antigravity))

    # Git must be installed before payload seeding configures its identity/helper.
    if config.has_agent_features() or config.git_credentials or config.git_ca_pems or config.clear_git_credentials:
        steps.append(("Installing Git for agent repositories", install_git_for_agent_repositories))

    # Install provider configuration and credentials before starting an
    # interface that probes those providers during its initial discovery.
    if config.agent_payload:
        steps.append(("Copying agent tool configuration", copy_agent_tooling_payload))
    elif config.git_author_name is not None or config.git_author_email is not None:
        steps.append(("Configuring Git commit identity", configure_git_commit_identity))

    if config.install_codex or config.install_claude or config.install_opencode:
        steps.append(("Configuring agent context budgets", configure_agent_context_defaults))

    # Claude's copied configuration can contain an older managed skill catalog.
    # Refresh after payload seeding so the current source owns managed guidance.
    if SKILL_AGENT_TOOLS.intersection(config.selected_agent_tools()):
        steps.append(
            ("Installing managed agent workflow skills", install_agent_workflow_skills)
        )

    if config.install_codex:
        steps.append(
            ("Configuring Codex security policy", configure_codex_security_policy)
        )
        steps.append(
            (
                "Configuring Codex authentication maintenance",
                configure_codex_auth_maintenance,
            )
        )
        steps.append(
            (
                "Checking Codex authentication freshness",
                run_codex_auth_maintenance,
            )
        )

    # Like the Codex policy, this precedes T3 so its first Claude session
    # already runs under the hardened boundary.
    if config.install_claude:
        steps.append(
            ("Configuring Claude Code security policy", configure_claude_security_policy)
        )

    if config.git_credentials or config.git_ca_pems or config.clear_git_credentials:
        from common.git_credential_steps import configure_git_https_credentials

        steps.append(
            (
                "Configuring managed Git HTTPS credentials",
                configure_git_https_credentials,
            )
        )

    install_t3 = "t3code" in (config.web_interfaces or [])
    if install_t3:
        steps.append(("Installing T3 Code web interface", install_t3code_web))
    elif config.disable_web_interface:
        steps.append(("Disabling managed T3 Code", disable_t3code_web))
    elif config.disable_device_pairing:
        steps.append(("Removing managed device-pairing portal", remove_device_pairing))

    agent_workload = bool(
        config.system_type.startswith("agent_")
        or config.install_codex or config.install_claude or config.install_opencode
        or config.install_antigravity
        or config.web_interfaces or config.agent_repos or config.agent_workspace
        or config.browser_automation
    )
    if agent_workload:
        steps.append(("Reconciling agent storage", reconcile_agent_storage))

    if install_t3 or config.disable_web_interface:
        steps.append(("Reconciling the T3 Code keep-awake default", configure_t3_power))

    # The updater records its own tools. The deferred T3 reload checks the
    # full selection again once setup has exited and the service is stable.
    if {"codex", "claude", "opencode"}.intersection(
        config.selected_agent_tools()
    ):
        steps.append(("Updating managed agent tools", update_managed_agent_tools))

    if config.browser_automation:
        from common.browser_automation_steps import install_browser_automation

        steps.append(("Installing agent browser automation", install_browser_automation))
    elif (
        agent_workload
        and not config.disable_browser_automation
        and config.system_type != "agent_vm_lite"
    ):
        from common.browser_automation_steps import (
            reconcile_existing_browser_automation,
        )

        steps.append(
            (
                "Reconciling existing agent browser automation",
                reconcile_existing_browser_automation,
            )
        )

    if config.install_git_lfs:
        steps.append(
            (
                "Installing Git LFS for agent repositories",
                install_git_lfs_for_agent_repositories,
            )
        )

    if config.agent_repos:
        steps.append(("Cloning agent repositories on target", clone_agent_repositories))
    elif config.system_type.startswith("agent_") or config.agent_workspace:
        steps.append(("Creating the repository directory", prepare_agent_workspace))
    # Prompt execution currently requires Codex. A monitoring-only panel must
    # not install an agent scheduler or prepare its private account storage.
    if config.install_codex and (
        config.system_type != "agent_vm_lite" or config.web_panel_port is not None
    ):
        from common.agent_task_steps import configure_agent_task_worker

        steps.append(("Configuring independent agent task worker", configure_agent_task_worker))


def extend_web_panel_steps(
    config: SetupConfig,
    steps: list[tuple[str, StepFunc]],
) -> None:
    """Append the optional authenticated web panel."""

    from plugins.headscale import extend_headscale_steps

    extend_headscale_steps(config, steps)

    from lib.guacamole_config import validate_guacamole_settings

    validate_guacamole_settings(config)

    from lib.privilege_setup import broker_enabled

    if broker_enabled(config) or config.disable_privilege_broker or config.disable_approval_panel or config.disable_web_panel:
        from common.privilege_broker_steps import configure_privilege_broker

        steps.append(("Configuring privilege approval broker", configure_privilege_broker))
    elif config.no_sudo is not None:
        from common.privilege_broker_steps import configure_sudo_policy

        steps.append(("Checking account privileges and polkit access", configure_sudo_policy))

    if config.web_panel_port is None and not config.disable_web_panel:
        return

    from common.web_panel_steps import configure_web_panel

    action = "Removing" if config.disable_web_panel else "Configuring"
    steps.append((f"{action} Basaltwater web panel", configure_web_panel))


def get_custom_step_functions() -> Mapping[str, StepFunc]:
    """Return plugin-owned custom step functions exported by the common capability."""

    from common.podman_network_steps import configure_podman_ipv4
    from common.steps import (
        check_restart_required,
        configure_auto_update_gogs,
        configure_auto_update_uv,
        configure_ipv4_preference,
        configure_locale,
        configure_mdns,
        configure_static_network,
        configure_system_hostname,
        configure_swap,
        configure_time_sync,
        check_debian_package_sources,
        ensure_sudo_installed,
        generate_ssh_key,
        install_apt_packages,
        install_cli_tools,
        install_control_plane_tools,
        install_flatpak_packages,
        install_go,
        install_mail_utils,
        install_node,
        install_python,
        ensure_python_alias,
        setup_user,
        update_and_upgrade_packages,
    )
    from common.publishing_steps import configure_auto_update_publishing, install_publishing_tools
    from common.agent_steps import (
        copy_agent_tooling_payload,
        clone_agent_repositories,
        prepare_agent_workspace,
        configure_codex_auth_maintenance,
        run_codex_auth_maintenance,
        install_agent_cli_launcher,
        install_agent_workflow_skills,
        install_git_for_agent_repositories,
        install_git_lfs_for_agent_repositories,
        install_claude,
        install_codex,
        install_github_cli,
        install_opencode,
        install_antigravity,
        update_managed_agent_tools,
        reconcile_agent_storage,
    )
    from common.agent_security_steps import (
        configure_agent_user_security,
        configure_claude_security_policy,
        configure_codex_security_policy,
    )
    from common.agent_context_steps import configure_agent_context_defaults
    from common.t3code_steps import install_t3code_web
    from common.web_panel_steps import configure_web_panel
    from common.agent_task_steps import configure_agent_task_worker
    from common.git_credential_steps import configure_git_https_credentials
    from common.privilege_broker_steps import configure_privilege_broker
    from common.browser_automation_steps import install_browser_automation
    from common.godot_steps import (
        configure_auto_update_godot,
        install_godot,
        install_godot_bundles,
    )

    return {
        "install_go": install_go,
        "install_node": install_node,
        "install_python": install_python,
        "ensure_python_alias": ensure_python_alias,
        "install_godot": install_godot,
        "install_godot_bundles": install_godot_bundles,
        "install_publishing_tools": install_publishing_tools,
        "configure_auto_update_publishing": configure_auto_update_publishing,
        "install_github_cli": install_github_cli,
        "install_codex": install_codex,
        "configure_codex_auth_maintenance": configure_codex_auth_maintenance,
        "run_codex_auth_maintenance": run_codex_auth_maintenance,
        "install_claude": install_claude,
        "install_opencode": install_opencode,
        "install_antigravity": install_antigravity,
        "update_managed_agent_tools": update_managed_agent_tools,
        "install_agent_cli_launcher": install_agent_cli_launcher,
        "install_agent_workflow_skills": install_agent_workflow_skills,
        "configure_agent_task_worker": configure_agent_task_worker,
        "install_t3code_web": install_t3code_web,
        "configure_web_panel": configure_web_panel,
        "configure_privilege_broker": configure_privilege_broker,
        "reconcile_agent_storage": reconcile_agent_storage,
        "copy_agent_tooling_payload": copy_agent_tooling_payload,
        "configure_codex_security_policy": configure_codex_security_policy,
        "configure_claude_security_policy": configure_claude_security_policy,
        "configure_agent_context_defaults": configure_agent_context_defaults,
        "install_browser_automation": install_browser_automation,
        "clone_agent_repositories": clone_agent_repositories,
        "prepare_agent_workspace": prepare_agent_workspace,
        "install_git_for_agent_repositories": install_git_for_agent_repositories,
        "configure_git_https_credentials": configure_git_https_credentials,
        "install_git_lfs_for_agent_repositories": install_git_lfs_for_agent_repositories,
        "configure_auto_update_uv": configure_auto_update_uv,
        "configure_auto_update_godot": configure_auto_update_godot,
        "update_and_upgrade_packages": update_and_upgrade_packages,
        "check_debian_package_sources": check_debian_package_sources,
        "ensure_sudo_installed": ensure_sudo_installed,
        "configure_locale": configure_locale,
        "configure_ipv4_preference": configure_ipv4_preference,
        "configure_system_hostname": configure_system_hostname,
        "configure_mdns": configure_mdns,
        "configure_static_network": configure_static_network,
        "setup_user": setup_user,
        "configure_agent_user_security": configure_agent_user_security,
        "generate_ssh_key": generate_ssh_key,
        "configure_time_sync": configure_time_sync,
        "install_cli_tools": install_cli_tools,
        "install_control_plane_tools": install_control_plane_tools,
        "check_restart_required": check_restart_required,
        "configure_auto_update_gogs": configure_auto_update_gogs,
        "install_mail_utils": install_mail_utils,
        "configure_swap": configure_swap,
        "install_apt_packages": install_apt_packages,
        "configure_podman_ipv4": configure_podman_ipv4,
        "install_flatpak_packages": install_flatpak_packages,
    }
