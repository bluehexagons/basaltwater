"""Local tooling composition for an existing CachyOS Plasma workstation."""

from __future__ import annotations

from typing import TYPE_CHECKING

from lib.plugin_registry import PluginDefinition, SystemTypeDefinition

if TYPE_CHECKING:
    from lib.config import SetupConfig
    from lib.types import StepFunc


PLUGIN = PluginDefinition(
    name="cachyos",
    module=__name__,
    plugin_kind="composition",
    dependencies=("core",),
    system_types=(SystemTypeDefinition(
        name="agent_cachyos",
        description="Local coding tools for existing CachyOS + KDE",
        order=33,
        default_auto_restart=False,
        default_auto_restart_force_days=0,
        default_agent_tools=("gh",),
        step_builder="plugins.cachyos:build_cachyos_steps",
    ),),
)


def build_cachyos_steps(config: SetupConfig) -> list[tuple[str, StepFunc]]:
    from common.cachyos_cleanup import (
        KEEP_VERSIONS, MIN_AGE_DAYS,
        cleanup_cachyos_packages, recover_cachyos_package_space, report_pending_package_configs,
    )
    from common.cachyos_steps import (
        install_cachyos_packages,
        configure_cachyos_desktop_control,
        desktop_automation_requested,
        install_cachyos_agents,
        configure_cachyos_agent_context,
        install_cachyos_skills,
        prepare_cachyos_workspace,
        install_cachyos_t3,
        install_cachyos_t3_desktop,
        report_cachyos_readiness,
        reconcile_cachyos_user_cache,
        save_cachyos_setup,
        report_cachyos_host_health,
        update_weekly_cleanup,
        upgrade_cachyos_packages,
    )
    from lib.agent.skill_bundles import SKILL_AGENT_TOOLS
    from lib.cachyos import validate_cachyos_config
    from common.cachyos_firewall import configure_firewall, firewall_requested
    from common.cachyos_software import install_software, selected_software
    from common.cachyos_development import install_cachyos_node_versions, update_cachyos_nvm_npm
    from common.cachyos_sunshine import configure as configure_sunshine
    from common.cachyos_ssh import configure as configure_ssh

    validate_cachyos_config(config)
    steps = [
        ("Observing workstation health (read-only)", report_cachyos_host_health),
        ("Recovering old package downloads if storage is low", recover_cachyos_package_space),
        ("Updating CachyOS system packages (pacman -Syu)", upgrade_cachyos_packages),
        ("Installing missing workstation packages", install_cachyos_packages),
    ]
    if desktop_automation_requested(config):
        steps.append(("Adding human desktop control to the application menu", configure_cachyos_desktop_control))
    if config.install_node_versions:
        steps.append(("Preparing user-local NVM for project Node versions", install_cachyos_node_versions))
    if config.update_nvm_npm:
        steps.append((f"Updating npm for NVM Node {config.update_nvm_npm}", update_cachyos_nvm_npm))
    if firewall_requested(config):
        steps.append(("Restricting workstation inbound access with UFW", configure_firewall))
    steps.append(("Installing or updating coding agents for the current user", install_cachyos_agents))
    if config.install_codex or config.install_claude or config.install_opencode:
        steps.append(("Configuring agent context budgets", configure_cachyos_agent_context))
    steps.append(("Preparing the local coding workspace", prepare_cachyos_workspace))
    if selected_software(config):
        steps.append(("Installing selected publishing and material tools (AUR review required)", install_software))
    # Providers discover skills at startup, so refresh these before loading T3.
    if SKILL_AGENT_TOOLS.intersection(config.selected_agent_tools()):
        steps.append(("Installing CachyOS workstation skills", install_cachyos_skills))
    if config.t3code_desktop:
        steps.append(("Installing T3 Code desktop and staging startup for setup completion", install_cachyos_t3_desktop))
    if config.web_interfaces:
        steps.append(("Installing or updating CachyOS T3 Code user service", install_cachyos_t3))
    if config.install_sunshine:
        steps.append(("Enabling Sunshine at KDE login and starting streaming host", configure_sunshine))
    steps.append(("Checking for pending pacman configuration review", report_pending_package_configs))
    steps.append(("Checking local coding tool readiness", report_cachyos_readiness))
    steps.append((f"Pruning old CachyOS package downloads (keeps {KEEP_VERSIONS} versions and {MIN_AGE_DAYS} days)",
                  cleanup_cachyos_packages))
    steps.append(("Updating the weekly cleanup if enabled", update_weekly_cleanup))
    steps.append(("Reconciling developer-tool caches", reconcile_cachyos_user_cache))
    # Start an enrollment deadline after potentially lengthy tool installation,
    # leaving the caller the requested window when setup returns.
    if config.install_ssh is not None:
        steps.append(("Configuring selected workstation SSH access", configure_ssh))
    if config.notify_specs:
        from common.notification_retry import configure_notification_retry
        steps.append(("Scheduling notification retries", configure_notification_retry))
    steps.append(("Saving successful local setup for basaltw refresh", save_cachyos_setup))
    return steps
