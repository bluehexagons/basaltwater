"""Install owned skill bundles without replacing personal supporting files."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import stat
import tempfile
from typing import Iterable

from lib.agent.skill_metadata import UNIVERSAL_SKILLS, has_managed_metadata, skill_front_matter
from lib.atomic_io import parse_json, read_json_file, write_json_atomic
from lib.validation import validate_filesystem_path


ANTIGRAVITY_CATALOG = ".gemini/config"
SKILL_CATALOG_PROVIDERS = (
    (".agents", ("codex", "opencode")),
    (".claude", ("claude",)),
    (ANTIGRAVITY_CATALOG, ("antigravity",)),
)
SKILL_AGENT_TOOLS = frozenset(tool for _, tools in SKILL_CATALOG_PROVIDERS for tool in tools)
BASE_AGENT_SKILL_NAMES = (
    *UNIVERSAL_SKILLS,
    "basaltwater-project-adoption",
    "basaltwater-agent-operations",
    "basaltwater-agent-tasks",
    "basaltwater-agent-workspace",
    "basaltwater-deploy-smoke",
    "basaltwater-shared-assets",
    "basaltwater-vm-triage",
)
BROWSER_AGENT_SKILL_NAMES = (
    "basaltwater-browser-testing",
    "basaltwater-playwright-testing",
    "basaltwater-t3-preview-testing",
)
T3_CAPABILITY_AGENT_SKILL_NAMES = (
    "basaltwater-t3code",
    "basaltwater-web-gateway",
)
T3_BROWSER_AGENT_SKILL_NAMES = (
    "basaltwater-browser-testing",
    "basaltwater-t3-preview-testing",
)
T3_AGENT_SKILL_NAMES = (
    *BASE_AGENT_SKILL_NAMES,
    *T3_CAPABILITY_AGENT_SKILL_NAMES,
)
_INVENTORY = ".basaltwater-files.json"
_RESOURCE_DIRS = {"references", "scripts", "assets", "agents"}
_MAX_AGENT_SKILL_BYTES = 256 * 1024
_MAX_RESOURCE_BYTES = 16 * 1024 * 1024


def managed_entrypoint(content: bytes) -> bool:
    """Recognize the shipped metadata field, never examples in the body."""
    if len(content) > 256 * 1024:
        return False
    if not content.startswith((b"---\n", b"---\r\n")):
        # Older plain entrypoints put the marker first or just after the name.
        return bool(re.match(rb"(?:name: [^\n]+\n)?managed-by: basaltwater(?:\r?\n|$)", content))
    header, _body = skill_front_matter(content.decode("utf-8", errors="surrogateescape"))
    return has_managed_metadata(header)


def skill_catalogs(agent_tools: Iterable[str]) -> tuple[str, ...]:
    """Return the distinct personal catalogs consumed by selected providers."""
    tools = set(agent_tools)
    return tuple(
        directory
        for directory, providers in SKILL_CATALOG_PROVIDERS
        if tools.intersection(providers)
    )


def check_skill_path(path: Path, uid: int) -> None:
    """Reject symlink ancestors and existing entries owned by another user."""
    path_str = os.fspath(path)
    validate_filesystem_path(path_str)
    ancestors: list[str] = []
    current = path_str
    while True:
        parent = os.path.dirname(current)
        if not parent or parent == current:
            break
        ancestors.append(parent)
        current = parent
    for ancestor in reversed(ancestors):
        if os.path.islink(ancestor):
            raise RuntimeError(f"Refusing unsafe agent skill path: {ancestor}")
    try:
        info = os.lstat(path_str)
    except (FileNotFoundError, NotADirectoryError):
        return
    if stat.S_ISLNK(info.st_mode):
        raise RuntimeError(f"Refusing unsafe agent skill path: {path}")
    if info.st_uid != uid:
        raise RuntimeError(f"Refusing agent skill path owned by another user: {path}")


def ensure_skill_directory(path: Path, uid: int, gid: int, *, mode: int = 0o755) -> bool:
    check_skill_path(path, uid)
    if path.exists():
        if not path.is_dir():
            raise RuntimeError(f"Refusing unsafe agent skill directory: {path}")
        return False
    path.mkdir(mode=mode)
    os.chown(path, uid, gid)
    return True


def _resource_name(name: str) -> bool:
    parts = PurePosixPath(name).parts
    return bool(
        len(parts) >= 2 and parts[0] in _RESOURCE_DIRS
        and str(PurePosixPath(name)) == name
        and all(part not in {".", ".."} for part in parts)
        and "\\" not in name
    )


def _read(path: Path, uid: int | None = None) -> bytes | None:
    if uid is not None:
        check_skill_path(path, uid)
    if not os.path.lexists(path):
        return None
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_RESOURCE_BYTES
            or (uid is not None and info.st_uid != uid)
        ):
            raise RuntimeError(f"Refusing unsafe managed agent skill file: {path}")
        content = stream.read(_MAX_RESOURCE_BYTES + 1)
    if len(content) > _MAX_RESOURCE_BYTES:
        raise RuntimeError(f"Managed agent skill file is too large: {path}")
    return content


def _digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def managed_agent_skill_ready(path: str, owner_uid: int) -> bool:
    """Verify a marked entrypoint and any recorded supporting resources."""

    descriptor = -1
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0),
        )
    except OSError:
        return False
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != owner_uid
            or stat.S_IMODE(metadata.st_mode) & 0o022
            or metadata.st_size > _MAX_AGENT_SKILL_BYTES
        ):
            return False
        with os.fdopen(descriptor, "rb") as file_obj:
            descriptor = -1
            content = file_obj.read(_MAX_AGENT_SKILL_BYTES + 1)
        return (
            len(content) <= _MAX_AGENT_SKILL_BYTES
            and b"managed-by: basaltwater" in content
            and skill_resources_ready(Path(path).parent, owner_uid)
        )
    except OSError:
        return False
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def browser_workflow_skills(
    home: str,
    owner_uid: int | None = None,
    *,
    catalog: str = ".agents",
) -> tuple[str, ...]:
    """Return installed basaltwater-managed browser workflow variants."""

    if owner_uid is None:
        try:
            owner_uid = os.stat(home).st_uid
        except OSError:
            return ()
    return tuple(
        skill_name
        for skill_name in BROWSER_AGENT_SKILL_NAMES
        if managed_agent_skill_ready(
            os.path.join(home, catalog, "skills", skill_name, "SKILL.md"),
            owner_uid,
        )
    )


def skill_resources_ready(directory: Path, uid: int) -> bool:
    """Check resource integrity and completeness against known shipped bundles."""
    try:
        entrypoint = directory / "SKILL.md"
        content = _read(entrypoint, uid)
        if content is None or not managed_entrypoint(content) or entrypoint.stat().st_mode & 0o022:
            return False
        recorded, complete = _inventory(directory, uid)
        if not complete:
            return False
        for name, digest in recorded.items():
            path = directory / name
            content = _read(path, uid)
            if content is None or _digest(content) != digest or path.stat().st_mode & 0o022:
                return False
        source = Path(__file__).resolve().parents[2] / "common/agent_skills" / directory.name
        if source.is_dir():
            # Legacy inventories establish no supporting-file coverage. Check
            # known source paths too, without equating completeness with freshness
            # or overwriting personal edits. The catalog reports those separately.
            for name in _source_bundle(source):
                if name == "SKILL.md" or name in recorded:
                    continue
                path = directory / name
                if _read(path, uid) is None or path.stat().st_mode & 0o022:
                    return False
        return True
    except (OSError, ValueError, RuntimeError):
        return False


def _inventory(directory: Path, uid: int) -> tuple[dict[str, str], bool]:
    """Return recorded resources and readiness for read-only catalog consumers."""
    files, _pending, complete = _inventory_state(directory, uid)
    return files, complete


def _inventory_state(directory: Path, uid: int) -> tuple[dict[str, str], dict[str, str], bool]:
    """Read old inventories and validate pending digests before trusting any state."""
    path = directory / _INVENTORY
    check_skill_path(path, uid)
    if not os.path.lexists(path):
        return {}, {}, True
    if path.stat().st_mode & 0o022:
        raise RuntimeError(f"Unsafe managed agent skill inventory: {path}")
    try:
        value = read_json_file(str(path))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Invalid managed agent skill inventory: {path}") from exc
    if (not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] != 1
            or type(value.get("complete", True)) is not bool):
        raise RuntimeError(f"Invalid managed agent skill inventory: {path}")
    complete = value.get("complete", True)
    files, pending = value.get("files"), value.get("pending", {})
    if "pending" in value and complete:
        raise RuntimeError(f"Invalid managed agent skill inventory: {path}")
    for resources in (files, pending):
        if not isinstance(resources, dict) or any(
            not isinstance(name, str) or not _resource_name(name)
            or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
            for name, digest in resources.items()
        ):
            raise RuntimeError(f"Invalid managed agent skill inventory: {path}")
    return files, pending, complete


def _read_managed_resources(
    directory: Path, recorded: dict[str, str], pending: dict[str, str], uid: int,
) -> tuple[dict[str, str], dict[str, bytes | None]]:
    """Snapshot recognized actual digests without adopting personal modifications.

    Each checkpoint needs only the recognized on-disk version and its next target,
    even across repeated interrupted attempts with different source versions.
    Missing or edited files retain a known digest for safe removal comparisons.
    Read every tracked path here so unsafe obsolete paths fail before any writes.
    """
    managed = {**pending, **recorded}
    cached: dict[str, bytes | None] = {}
    for name in managed:
        content = _read(directory / name, uid)
        cached[name] = content
        if content is not None:
            digest = _digest(content)
            if digest in {recorded.get(name), pending.get(name)}:
                managed[name] = digest
    return managed, cached


def _managed_resources(directory: Path, recorded: dict[str, str], pending: dict[str, str],
                       uid: int) -> dict[str, str]:
    managed, _cached = _read_managed_resources(directory, recorded, pending, uid)
    return managed


def _source_bundle(source: Path) -> dict[str, tuple[bytes, int]]:
    validate_filesystem_path(str(source), must_exist=True)
    if source.is_symlink() or not source.is_dir():
        raise RuntimeError(f"Managed agent skill source is unsafe: {source}")
    files: dict[str, tuple[bytes, int]] = {}

    def visit(directory: Path) -> None:
        for path in sorted(directory.iterdir()):
            name = path.relative_to(source).as_posix()
            if path.is_symlink():
                raise RuntimeError(f"Refusing symlinked managed agent skill source: {path}")
            # Running helpers or repository compilation must not change the
            # distributable bundle or make installed guidance look incomplete.
            if path.name == "__pycache__" or path.suffix in {".pyc", ".pyo"}:
                continue
            if path.is_dir():
                if PurePosixPath(name).parts[0] not in _RESOURCE_DIRS:
                    raise RuntimeError(f"Unsupported managed agent skill resource: {path}")
                visit(path)
            else:
                if name != "SKILL.md" and not _resource_name(name):
                    raise RuntimeError(f"Unsupported managed agent skill resource: {path}")
                content = _read(path)
                if content is None:
                    raise RuntimeError(f"Managed agent skill source disappeared: {path}")
                files[name] = (content, 0o755 if path.stat().st_mode & 0o111 else 0o644)

    visit(source)
    entrypoint = files.get("SKILL.md", (b"", 0))[0]
    if not managed_entrypoint(entrypoint):
        raise RuntimeError(f"Managed agent skill entrypoint is missing or invalid: {source}")
    files["SKILL.md"] = (entrypoint, 0o644)
    return files


def _write(path: Path, content: bytes, mode: int, uid: int, gid: int) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix=".basaltwater-skill-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.chown(temporary, uid, gid)
        check_skill_path(path, uid)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _remove_resources(directory: Path, recorded: dict[str, str], uid: int) -> bool:
    """Remove only unchanged, recorded resources and their empty directories."""
    changed = False
    parents: set[Path] = set()
    for name, digest in recorded.items():
        path = directory / name
        content = _read(path, uid)
        if content is not None and _digest(content) == digest:
            path.unlink()
            changed = True
        parents.update(parent for parent in path.parents if directory in parent.parents)
    for parent in sorted(parents, key=lambda path: len(path.parts), reverse=True):
        check_skill_path(parent, uid)
        if parent.exists() and parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
    return changed


def install_skill_bundle(
    source: Path,
    directory: Path,
    uid: int,
    gid: int,
    *,
    source_files: dict[str, tuple[bytes, int]] | None = None,
) -> bool:
    """Refresh a bundle, preflighting collisions before replacing any files."""
    files = _source_bundle(source) if source_files is None else source_files
    check_skill_path(directory, uid)
    if directory.exists() and not directory.is_dir():
        raise RuntimeError(f"Refusing unsafe agent skill directory: {directory}")
    recorded, pending, complete = _inventory_state(directory, uid)
    recorded, cached_reads = _read_managed_resources(directory, recorded, pending, uid)
    inventory = {name: _digest(content) for name, (content, _mode) in files.items() if name != "SKILL.md"}
    checked_parents: set[Path] = {directory}
    previous: dict[str, bytes | None] = {}
    for name, (content, _mode) in files.items():
        path = directory / name
        for parent in path.parents:
            if parent in checked_parents or parent == directory.parent:
                break
            check_skill_path(parent, uid)
            if parent.exists() and not parent.is_dir():
                raise RuntimeError(f"Refusing unsafe agent skill directory: {parent}")
            checked_parents.add(parent)
        previous[name] = cached_reads[name] if name in cached_reads else _read(path, uid)
        if previous[name] is None:
            continue
        if name == "SKILL.md":
            if not managed_entrypoint(previous[name]):
                raise RuntimeError(f"Refusing to replace unmanaged agent skill: {path}")
        elif name not in recorded or _digest(previous[name]) not in {recorded[name], inventory[name]}:
            raise RuntimeError(f"Refusing to replace personal or modified agent skill resource: {path}")
    stale = {name: digest for name, digest in recorded.items() if name not in files}
    changed = ensure_skill_directory(directory, uid, gid)
    # Persist recognized actual contents and the next target before publishing
    # any files. A retry may use a newer source or roll back, so it cannot rely
    # on the source still containing the digests of this attempt's writes.
    claimed = {
        **recorded,
        **{name: digest for name, digest in inventory.items() if name not in recorded},
    }
    updating = not complete or changed or inventory != recorded or any(
        previous[name] != content or stat.S_IMODE((directory / name).stat().st_mode) != mode
        for name, (content, mode) in files.items()
    )
    if updating:
        write_json_atomic(str(directory / _INVENTORY),
                          {"version": 1, "complete": False, "files": claimed,
                           "pending": inventory}, uid=uid, gid=gid)
        changed = True
    for name, (content, mode) in files.items():
        path = directory / name
        for parent in reversed(path.parents):
            if directory in parent.parents:
                changed = ensure_skill_directory(parent, uid, gid) or changed
        if previous[name] != content:
            _write(path, content, mode, uid, gid)
            changed = True
        else:
            if stat.S_IMODE(path.stat().st_mode) != mode:
                os.chmod(path, mode)
                changed = True
            os.chown(path, uid, gid)
    changed = _remove_resources(directory, stale, uid) or changed
    if updating:
        write_json_atomic(str(directory / _INVENTORY),
                          {"version": 1, "complete": True, "files": inventory}, uid=uid, gid=gid)
        changed = True
    inventory_path = directory / _INVENTORY
    if inventory_path.exists() and stat.S_IMODE(inventory_path.stat().st_mode) != 0o600:
        inventory_path.chmod(0o600)
        changed = True
    return changed


def legacy_antigravity_manifest(home: Path, uid: int) -> Path | None:
    """Find the skills.json that Basaltwater generated before it installed skills directly.

    It points Antigravity at the shared catalog and leaves out skills added since.
    Anything else in the file makes it personal. Skills must already be installed
    directly, so that retiring the file never takes one away.
    """
    path = home / ANTIGRAVITY_CATALOG / "skills.json"
    shared, direct = home / ".agents/skills", path.parent / "skills"
    try:
        content = _read(path, uid)
        value = None if content is None else parse_json(content)
    except (OSError, ValueError, RuntimeError):
        return None
    entry = value["entries"][0] if (
        isinstance(value, dict) and set(value) == {"entries"}
        and isinstance(value["entries"], list) and len(value["entries"]) == 1
    ) else None
    if not isinstance(entry, dict) or set(entry) != {"path", "include_only"} or entry["path"] != str(shared):
        return None
    names = entry["include_only"]
    if not isinstance(names, list) or not names or any(
        not isinstance(name, str) or not re.fullmatch(r"basaltwater-[a-z0-9-]{1,64}", name) for name in names
    ):
        return None
    if any((shared / name / "SKILL.md").exists() and not (direct / name / "SKILL.md").is_file() for name in names):
        return None
    return path


def remove_skill_bundle(directory: Path, uid: int) -> bool:
    """Retire managed guidance while preserving personal and edited resources."""
    check_skill_path(directory, uid)
    entrypoint = directory / "SKILL.md"
    content = _read(entrypoint, uid)
    if content is None or not managed_entrypoint(content):
        return False
    recorded, pending, _complete = _inventory_state(directory, uid)
    recorded = _managed_resources(directory, recorded, pending, uid)
    _remove_resources(directory, recorded, uid)
    entrypoint.unlink()
    inventory = directory / _INVENTORY
    if inventory.exists():
        inventory.unlink()
    if not any(directory.iterdir()):
        directory.rmdir()
    return True
