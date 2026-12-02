"""Registry-backed step resolution for system types."""

from __future__ import annotations

from lib.config import SetupConfig
from lib.plugin_registry import resolve_step_builder
from lib.types import StepFunc


def get_steps_for_system_type(config: SetupConfig) -> list[tuple[str, StepFunc]]:
    """Build step list for a system type using plugin-registered step builders."""

    steps = resolve_step_builder(config.system_type)(config)
    if config.system_type != "custom_steps" and (config.is_build_server or config.disable_build_host):
        from common.build_host_steps import configure_build_host

        if all(step is not configure_build_host for _, step in steps):
            flag = "--no-build-server" if config.disable_build_host else "--build-server"
            raise ValueError(
                f"{flag} requires a profile that configures the managed builder. "
                f"The {config.system_type} setup plan has no builder step."
            )
    return steps
