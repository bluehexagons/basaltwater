"""Controller preparation of flags-only managed build enrollment."""

from __future__ import annotations

import argparse
import copy
import os
import tempfile

from lib.config import SetupConfig
from lib.lazy_imports import lazy_names


__getattr__, _lazy = lazy_names(globals(), {
    "parse_build_host_enrollment": ("common.build_host_steps", "parse_build_host_enrollment"),
    "parse_build_target_enrollment": ("common.build_target_steps", "parse_build_target_enrollment"),
    "DEFAULT_POLICY_LIMITS": ("lib.builds.enrollment", "DEFAULT_POLICY_LIMITS"),
    "generate_builder_enrollment": ("lib.builds.enrollment", "generate_builder_enrollment"),
    "generate_enrollments": ("lib.builds.enrollment", "generate_enrollments"),
    "generate_general_builder_enrollment": ("lib.builds.enrollment", "generate_general_builder_enrollment"),
    "_protocol_limits": ("lib.builds.host_policy", "_protocol_limits"),
    "_check_private_identity": ("lib.builds.selection", "_check_private_identity"),
    "_local_path": ("lib.builds.selection", "_local_path"),
    "_public_companion": ("lib.builds.selection", "_public_companion"),
    "_private_directory": ("lib.builds.setup", "_private_directory"),
    "validate_build_setup_selection": ("lib.builds.setup", "validate_build_setup_selection"),
    "prepare_setup_sources": ("lib.builds.setup_sources", "prepare_setup_sources"),
    "validate_deploy_specs": ("lib.setup_rules.deployments", "validate_deploy_specs"),
    "validate_hosted_flags": ("lib.setup_rules.virtual_machines", "validate_hosted_flags"),
    "validate_positive_integer": ("lib.validation", "validate_positive_integer"),
    "validate_host": ("lib.validators", "validate_host"),
    "get_workspace_dir": ("lib.workspace", "get_workspace_dir"),
})


def _principal(enrollment: dict | None, key: str) -> str:
    if enrollment is None:
        return "deploy"
    matches = [name for name, value in enrollment["keys"].items() if value == key]
    if len(matches) != 1:
        raise ValueError("Selected SSH public companion must match exactly one existing enrollment principal")
    return matches[0]


def _merge(enrollment: dict | None, generated: dict, *, builder: bool,
           principal: str, overrides: dict[str, int], args: argparse.Namespace) -> dict:
    result = copy.deepcopy(generated if enrollment is None else enrollment)
    if enrollment is not None:
        if builder:
            current = result["policy"]["principals"][principal]["projects"]
            additions = generated["policy"]["principals"][principal]["projects"]
        else:
            current = result["policy"]["applications"]
            additions = generated["policy"]["applications"]
        # Explicit project selection narrows this controller's general grant.
        # Keep its resource ceilings for new project grants unless overridden.
        general = current.pop("*", None) if builder and "*" not in additions else None
        for name, grant in additions.items():
            previous = current.get(name, general)
            if previous is not None:
                if not builder and (previous["deployment_root"] != grant["deployment_root"]
                                    or previous["project"] != grant["project"]):
                    raise ValueError("Automatic target enrollment cannot change existing roots or project identities")
                if not builder:
                    grant["principals"] = sorted(set(previous["principals"]) | set(grant["principals"]))
                grant["limits"] = dict(previous["limits"])
                grant["limits"].update({key: value for key, value in overrides.items()
                                       if builder or key in grant["limits"]})
            current[name] = grant
    for field in ("max_records", "max_bytes"):
        value = vars(args).get("build_" + field)
        if value is not None:
            result[field] = value
    parser = _lazy("parse_build_host_enrollment") if builder else _lazy("parse_build_target_enrollment")
    return parser(result)


def prepare_cli_build_enrollments(
    config: SetupConfig, args: argparse.Namespace, *, workspace: str | None = None,
) -> None:
    """Compile explicit CLI authority into the normal saved enrollment fields.

    No policy files are published. Temporary pinned source inputs are removed
    on every exit. Call once after patch merging and before provisioning,
    credential storage or remote mutation. Existing grants remain snapshots
    unless the operator explicitly requests generated authority again.
    """
    options = vars(args)
    projects = options.get("build_project")
    builder = bool(projects) or (config.is_build_server and (
        config.build_host_enrollment is None or options.get("build_limit")
        or options.get("build_max_bytes") is not None or options.get("build_max_records") is not None
    ))
    raw_limits = options.get("build_limit") or []
    capacity = any(options.get("build_" + field) is not None
                   for field in ("max_bytes", "max_records"))
    explicit_target = options.get("build_target_auto", False)
    explicit_target_policy = options.get("build_target_policy") or options.get("build_target_enrollment_json")
    update_selected_limits = (
        options.get("build_on") is not None and (raw_limits or capacity) and not explicit_target_policy
    )
    target = explicit_target or (config.build_on is not None and not config.disable_build_target
                                 and (config.build_target_enrollment is None or update_selected_limits))
    if not builder and not target:
        if raw_limits or capacity:
            raise ValueError("Build policy limits require builder enrollment or --build-target-auto")
        return
    from lib.setup_common import _apply_hosted_proxmox_defaults

    _apply_hosted_proxmox_defaults(config, workspace)
    if not _lazy("validate_host")(config.host):
        raise ValueError("Invalid build enrollment host")
    if config.machine_type not in {"vm", "hardware"} or config.host in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("Generated build enrollment requires a remote Debian VM or hardware host")
    _lazy("validate_hosted_flags")(config)
    if builder:
        if not config.is_build_server or config.disable_build_host:
            raise ValueError("--build-project requires an enabled --build-server")
        if projects and (options.get("build_host_policy") or options.get("build_host_enrollment_json")):
            raise ValueError("Choose --build-project or explicit builder enrollment")
    if target:
        if explicit_target_policy:
            raise ValueError("Choose --build-target-auto or explicit target enrollment")
        if explicit_target and options.get("disable_build_target"):
            raise ValueError("Choose --build-target-auto or --no-build-target")
        selection = copy.copy(config)
        if explicit_target:
            selection.disable_build_target = False
        _lazy("validate_build_setup_selection")(selection, require_enrollment=False)
    specs = projects if projects else config.deploy_specs
    if specs:
        _lazy("validate_deploy_specs")(specs)
    default_limits = _lazy("DEFAULT_POLICY_LIMITS")
    validate_positive_integer = _lazy("validate_positive_integer")
    overrides: dict[str, int] = {}
    for name, raw in raw_limits:
        if name not in default_limits or name in overrides:
            raise ValueError("--build-limit requires a unique supported resource name")
        overrides[name] = validate_positive_integer(raw, "--build-limit " + name)
    limits = _lazy("_protocol_limits")(dict(default_limits, **overrides), "Generated policy limits")
    for field in ("max_records", "max_bytes"):
        value = options.get("build_" + field)
        if value is not None:
            validate_positive_integer(str(value), "--build-" + field.replace("_", "-"))
    try:
        identity = _lazy("_local_path")(config.ssh_key or "~/.ssh/id_ed25519", "SSH identity file")
        _lazy("_check_private_identity")(identity)
        key = _lazy("_public_companion")(identity + ".pub")
        existing = config.build_host_enrollment if builder else config.build_target_enrollment
        principal = _principal(existing, key)
        if builder and not projects:
            generated = _lazy("generate_general_builder_enrollment")(key, principal=principal, limits=limits)
            if existing is not None:
                # Resource updates must never widen a deliberately restricted
                # enrollment into permission to build every project.
                generated = copy.deepcopy(existing)
                for grant in generated["policy"]["principals"][principal]["projects"].values():
                    grant["limits"].update(overrides)
            result = _merge(existing, generated, builder=True, principal=principal,
                            overrides=overrides, args=args)
            config.build_host_enrollment = result
            print("  Managed builder enrollment prepared; target deployment authority is granted separately")
            return
        root = _lazy("get_workspace_dir")() if workspace is None else workspace
        _lazy("_private_directory")(root)
        with tempfile.TemporaryDirectory(prefix="basaltwater-build-policy-", dir=root) as temporary:
            os.chmod(temporary, 0o700)
            prepared = _lazy("prepare_setup_sources")(specs, temporary)
            if projects:
                generated = _lazy("generate_builder_enrollment")(
                    prepared, builder_key=key, principal=principal, limits=limits,
                )
            else:
                _, generated = _lazy("generate_enrollments")(
                    prepared, builder_key=key, target_key=key, principal=principal, limits=limits,
                )
            result = _merge(existing, generated, builder=bool(projects), principal=principal,
                            overrides=overrides, args=args)
    except (OSError, TimeoutError) as exc:
        raise ValueError(f"Build policy preparation failed: {exc}") from exc
    if projects:
        config.build_host_enrollment = result
    else:
        config.build_target_enrollment = result
        config.disable_build_target = False
    kind = "builder projects" if projects else "target applications"
    names = (result["policy"]["principals"][principal]["projects"] if projects
             else result["policy"]["applications"])
    print(f"  Generated {kind}: {', '.join(names)} (saved with setup; no policy files required)")
