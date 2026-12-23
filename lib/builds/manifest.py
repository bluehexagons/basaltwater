"""Select build inputs from manifests without carrying deployment authority."""

from __future__ import annotations

from typing import Any, Mapping
import shlex

from lib.builds.protocol import DEFAULT_LIMITS, parse_build_request
from lib.project_manifest import Manifest, artifact_paths
from lib.project_build_tools import source_runtimes


DEBIAN_PLATFORM = {"os": "linux", "architecture": "x86_64", "baseline": "debian-13"}
CI_STAGES = ("install", "build", "test")


def manifest_components(manifest: Manifest, *, workflow: bool = False) -> list[dict[str, Any]]:
    """Select commands, build environment and exports, excluding runtime inputs."""
    if isinstance(manifest, Manifest) and manifest.ci and (workflow or not manifest.components):
        commands = []
        for stage in CI_STAGES:
            for step in manifest.ci.get(stage, []):
                arguments = ["env", *[f"{name}={value}" for name, value in step.env.items()], *step.argv]
                commands.append("cd " + shlex.quote(step.directory) + " && " + shlex.join(arguments))
        if not commands:
            raise ValueError("Build workflow has no commands")
        return [{"name": "workflow", "type": "task", "artifacts": [], "commands": commands, "env": {}}]
    if not isinstance(manifest, Manifest) or not manifest.components:
        raise ValueError("Remote builds require a manifest with deployment components")
    return [{"name": item.name, "type": item.type, "artifacts": artifact_paths(item),
             "commands": list(item.build), "env": dict(item.env)}
            for item in manifest.components]


def request_from_manifest(manifest: Manifest, *, request_id: str, project: str,
                          source: object, platform: object,
                          limits: Mapping[str, int] | None = None, workflow: bool = False) -> dict[str, Any]:
    """Create the exact bounded build document from a separately pinned source."""
    return parse_build_request({
        "schema": 1, "request_id": request_id, "project": project,
        "source": source, "platform": platform, "components": manifest_components(manifest, workflow=workflow),
        "limits": dict(DEFAULT_LIMITS if limits is None else limits),
    })


def validate_manifest_request(manifest: Manifest, request: object) -> dict[str, Any]:
    """Check the pinned manifest again before executing the admitted commands."""
    job = parse_build_request(request)
    workflow = any(component["type"] == "task" for component in job["components"])
    if job["components"] != manifest_components(manifest, workflow=workflow):
        raise ValueError("Build commands, environment or exports differ from the source manifest")
    return job


def required_tools(manifest: Manifest, *, source_path: str | None = None) -> list[str]:
    """Honor explicit runtimes or infer markers from the pinned source tree."""
    manifest_components(manifest)
    if manifest.build_runtimes is None:
        if manifest.ci or any(item.build for item in manifest.components):
            if source_path is None:
                raise ValueError("Runtime inference requires pinned source_path or explicit build_runtimes")
            return source_runtimes(source_path)
        return []
    tools = manifest.build_runtimes
    if (not isinstance(tools, list) or len(tools) > 3
            or any(not isinstance(item, str) or item not in {"go", "node", "python"} for item in tools)
            or len(set(tools)) != len(tools)):
        raise ValueError("Remote build runtimes must be distinct supported tool names")
    return list(tools)


def check_tool_readiness(manifest: Manifest, versions: Mapping[str, str], *,
                         source_path: str | None = None) -> dict[str, str]:
    """Select observed tools after a trusted worker has probed installed versions."""
    tools = required_tools(manifest, source_path=source_path)
    if any(not isinstance(versions.get(name), str) or not versions[name].strip() for name in tools):
        raise ValueError("A declared remote build tool is unavailable")
    return {name: versions[name] for name in tools}
