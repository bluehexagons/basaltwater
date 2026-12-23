"""Read-only inventory of installed Basaltwater guidance, independent of a harness."""

from __future__ import annotations

from collections.abc import Collection
import json
import os
from pathlib import Path
import stat

from lib.agent_skill_bundles import (
    ANTIGRAVITY_CATALOG,
    SKILL_CATALOG_PROVIDERS,
    _INVENTORY,
    _digest,
    _inventory,
    _read,
    _source_bundle,
    check_skill_path,
    managed_entrypoint,
)
from lib.validation import validate_filesystem_path


SOURCE_ROOT = Path(__file__).resolve().parents[1] / "common/agent_skills"


def _source_skills() -> dict[str, Path]:
    return {path.name: path for path in sorted(SOURCE_ROOT.iterdir()) if path.is_dir()}


def installed_skill_names(home: str) -> list[str]:
    """Find present, safely owned entrypoints without reading bundle contents."""
    validate_filesystem_path(home, must_exist=True)
    root = Path(home)
    uid = root.stat().st_uid
    names = []
    for name in _source_skills():
        for catalog, _providers in SKILL_CATALOG_PROVIDERS:
            path = root / catalog / "skills" / name / "SKILL.md"
            if not os.path.lexists(path):
                continue
            try:
                check_skill_path(path, uid)
                info = path.stat()
            except (OSError, ValueError, RuntimeError):
                continue
            if stat.S_ISREG(info.st_mode) and info.st_uid == uid and not info.st_mode & 0o022:
                names.append(name)
                break
    return names


def _measurement(status: str = "unmeasured") -> dict[str, object]:
    return {"status": status, "measured_files": 0,
            "utf8_bytes": 0 if status == "complete" else None,
            "code_points": 0 if status == "complete" else None}


def _measure(content: bytes) -> dict[str, object]:
    """Count exact bytes and decoded code points without newline normalization."""
    try:
        characters = len(content.decode("utf-8"))
    except UnicodeDecodeError:
        return _measurement("incomplete")
    return {"status": "complete", "measured_files": 1,
            "utf8_bytes": len(content), "code_points": characters}


def _combined_status(statuses: list[str]) -> str:
    if not statuses or all(status == "unmeasured" for status in statuses):
        return "unmeasured"
    return "complete" if all(status == "complete" for status in statuses) else "incomplete"


def _sum_measurements(measurements: list[dict[str, object]]) -> dict[str, object]:
    status = _combined_status([item["status"] for item in measurements])
    result = _measurement(status)
    result["measured_files"] = sum(item["measured_files"] for item in measurements)
    if result["measured_files"]:
        for key in ("utf8_bytes", "code_points"):
            result[key] = sum(item[key] or 0 for item in measurements)
    return result


def _footprint(entrypoint: dict[str, object], references: dict[str, object]) -> dict[str, object]:
    return {"status": _combined_status([entrypoint["status"], references["status"]]),
            "entrypoint": entrypoint, "references": references}


def _sum_footprints(footprints: list[dict[str, object]]) -> dict[str, object]:
    return _footprint(*(_sum_measurements([item[key] for item in footprints])
                        for key in ("entrypoint", "references")))


def _is_reference(name: str) -> bool:
    return name.startswith("references/") and name.lower().endswith(".md")


def _opencode_override(home: str, name: str, uid: int) -> bool | None:
    """Check common higher-priority global paths without reading personal skills."""
    directory = Path(home) / ".config/opencode/skills"
    try:
        for path in (directory / f"{name}.md", directory / name / "SKILL.md"):
            check_skill_path(path, uid)
            if path.is_file():
                return True
    except (OSError, RuntimeError, ValueError):
        return None
    return False


def _antigravity_manifest_present(home: str, uid: int) -> bool | None:
    """Check whether ~/.gemini/config/skills.json exists without reading it."""
    path = Path(home) / ANTIGRAVITY_CATALOG / "skills.json"
    try:
        check_skill_path(path, uid)
        if not os.path.lexists(path):
            return False
        return True if stat.S_ISREG(path.lstat().st_mode) else None
    except (OSError, RuntimeError, ValueError):
        return None


def _bundle_digest(files: dict[str, tuple[bytes, int]]) -> str:
    """Identify compared bundle bytes and delivery modes, independent of paths."""
    return _digest(json.dumps([
        [name, _digest(content), mode] for name, (content, mode) in sorted(files.items())
    ], separators=(",", ":")).encode("utf-8"))


def inspect_skill_catalogs(home: str, *, names: Collection[str] | None = None) -> dict[str, object]:
    """Compare known skill bundles, optionally restricted to selected names."""
    validate_filesystem_path(home, must_exist=True)
    uid = Path(home).stat().st_uid
    sources = _source_skills()
    if names is not None:
        sources = {name: source for name, source in sources.items() if name in names}
    catalogs = []
    for directory, providers in SKILL_CATALOG_PROVIDERS:
        root = Path(home) / directory / "skills"
        entries = []
        for name, source in sources.items():
            destination = root / name
            if not os.path.lexists(destination):
                continue
            status = "current"
            entrypoint_size = _measurement()
            references_size = _measurement()
            provenance = {"delivered_revision": None, "session_loaded_revision": None,
                          "delivery_metadata": "unknown", "bundle_sha256": None,
                          "comparison_bundle_sha256": None, "drift": None}
            try:
                check_skill_path(destination, uid)
                entrypoint = _read(destination / "SKILL.md", uid)
                if entrypoint is None:
                    status = "incomplete"
                    entrypoint_size = _measurement("incomplete")
                elif (destination / "SKILL.md").stat().st_mode & 0o022:
                    status = "unsafe"
                elif not managed_entrypoint(entrypoint):
                    status = "personal"
                else:
                    entrypoint_size = _measure(entrypoint)
                    files = _source_bundle(source)
                    recorded, complete = _inventory(destination, uid)
                    if not complete:
                        status = "incomplete"
                    inventory = destination / _INVENTORY
                    provenance["delivery_metadata"] = "resource-inventory" if inventory.exists() else "unknown-legacy"
                    expected_inventory = {
                        name: _digest(content)
                        for name, (content, _mode) in files.items() if name != "SKILL.md"
                    }
                    # Legacy bundles may lack an inventory. Existing records
                    # must match too, including resources removed from source.
                    different = inventory.exists() and recorded != expected_inventory
                    references = []
                    delivered = {}
                    provenance["comparison_bundle_sha256"] = _bundle_digest(files)
                    # Obsolete recorded references are outside the known source
                    # reads. Report an incomplete measurement without opening them.
                    references_complete = not any(
                        _is_reference(name) and name not in files for name in recorded
                    )
                    for relative, (expected, mode) in files.items():
                        path = destination / relative
                        content = entrypoint if relative == "SKILL.md" else _read(path, uid)
                        if content is None:
                            status = "incomplete"
                            if _is_reference(relative):
                                references_complete = False
                            continue
                        if path.stat().st_mode & 0o022:
                            status = "unsafe"
                            break
                        delivered[relative] = (content, stat.S_IMODE(path.stat().st_mode))
                        if _is_reference(relative):
                            references.append(_measure(content))
                        different = different or content != expected or stat.S_IMODE(path.stat().st_mode) != mode
                    references_size = _sum_measurements(references) if references else _measurement("complete")
                    if not references_complete:
                        references_size["status"] = "incomplete"
                    if references_size["status"] != "complete" and not references_size["measured_files"]:
                        references_size = _measurement("incomplete")
                    if status == "current" and different:
                        status = "different"
                    # Obsolete inventory paths are not read, so no full digest
                    # can be claimed when the compared bundle is incomplete.
                    if len(delivered) == len(files) and not set(recorded) - set(files):
                        provenance["bundle_sha256"] = _bundle_digest(delivered)
                    provenance["drift"] = True if status == "different" else False if status == "current" else None
            except (OSError, ValueError, RuntimeError):
                status = "unsafe"
            if status == "unsafe":
                entrypoint_size, references_size = _measurement(), _measurement()
                provenance.update(bundle_sha256=None, comparison_bundle_sha256=None, drift=None,
                                  delivery_metadata="unknown")
            entries.append({"name": name, "path": str(destination / "SKILL.md"), "status": status,
                            "provenance": provenance,
                            "instruction_footprint": _footprint(entrypoint_size, references_size)})
            if "opencode" in providers:
                entries[-1]["opencode_global_override"] = _opencode_override(home, name, uid)
        catalog_entry: dict[str, object] = {
            "path": str(root), "providers": list(providers), "skills": entries,
            "instruction_footprint": _sum_footprints([entry["instruction_footprint"] for entry in entries]),
        }
        if "antigravity" in providers:
            catalog_entry["antigravity_manifest_present"] = _antigravity_manifest_present(home, uid)
        catalogs.append(catalog_entry)
    return {
        "catalogs": catalogs,
        "instruction_footprint": _sum_footprints([
            entry["instruction_footprint"] for catalog in catalogs for entry in catalog["skills"]
        ]),
        "session_access": "unverified",
        "session_loaded_revision": None,
        "delivered_revision": None,
        "instructions": "Catalog presence does not prove that a session enabled or loaded a skill. "
                        "Check the active agent's skill list and configuration; pass relevant absolute "
                        "skill paths to fresh subagents. On Linux, update installed guidance with 'basaltw agent skills refresh'.",
    }
