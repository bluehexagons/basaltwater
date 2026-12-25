"""Debian APT source detection and repair helpers."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import stat
import tempfile
from dataclasses import dataclass, replace
from itertools import groupby
from typing import Optional
from urllib.parse import urlparse

from lib.atomic_io import write_text_atomic
from lib.remote_utils import read_os_release
from lib.validation import validate_debian_codename, validate_filesystem_path


OFFICIAL_DEBIAN_MIRROR = "https://deb.debian.org/debian"
OFFICIAL_DEBIAN_SECURITY_MIRROR = "https://security.debian.org/debian-security"
DEBIAN_ARCHIVE_KEYRING = "/usr/share/keyrings/debian-archive-keyring.gpg"
DEBIAN_ARCHIVE_KEYRING_PGP = "/usr/share/keyrings/debian-archive-keyring.pgp"
MANAGED_SOURCE_FILENAME = "basaltwater-debian.sources"
MANAGED_SOURCE_MARKER = "# Managed by basaltwater"
_DEFAULT_DEBIAN_ARCHIVE_KEYRING = DEBIAN_ARCHIVE_KEYRING
_DEBIAN_COMPONENT_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+.-]*$")
_SOURCE_PART_NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*\.(?:list|sources)")
_DISABLED_DEB822_VALUE = re.compile(r"no|false|without|off|disable|[+-]?(?:0+|0x0+)")


@dataclass(frozen=True)
class AptSourceEntry:
    """One active Debian repository and suite parsed from an APT source file."""

    path: str
    uri: str
    suite: str
    components: tuple[str, ...]
    mirror_uri: str | None = None

    @property
    def archive_uri(self) -> str:
        return self.mirror_uri or self.uri


@dataclass(frozen=True)
class AptSourceStatus:
    """The Debian source properties required before package installation."""

    codename: str
    entries: tuple[AptSourceEntry, ...]
    cdrom_sources: tuple[str, ...]
    has_official_base: bool
    has_official_security: bool


def _find_debian_archive_keyring() -> Optional[str]:
    """Return the installed Debian archive keyring path.

    Debian 13 keeps the historical ``.gpg`` name as a compatibility symlink
    to the canonical ``.pgp`` keyring. Prefer the canonical path while
    retaining the old path for older Debian releases and tests that provide a
    temporary keyring.
    """

    candidates = []
    if DEBIAN_ARCHIVE_KEYRING != _DEFAULT_DEBIAN_ARCHIVE_KEYRING:
        candidates.append(DEBIAN_ARCHIVE_KEYRING)
    candidates.extend((DEBIAN_ARCHIVE_KEYRING_PGP, DEBIAN_ARCHIVE_KEYRING))
    for path in dict.fromkeys(candidates):
        if os.path.isfile(path):
            return path
    return None


def get_debian_codename(os_release_path: str = "/etc/os-release") -> str:
    """Return and validate the installed Debian release codename."""

    release = read_os_release(os_release_path)
    if release.get("ID", "").lower() != "debian":
        raise RuntimeError("Debian APT source repair requires a Debian target")

    codename = release.get("VERSION_CODENAME", "").lower()
    if not codename:
        raise RuntimeError(
            "Debian release codename is unavailable in /etc/os-release; "
            "repair APT sources manually before continuing"
        )
    try:
        return validate_debian_codename(codename)
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc


def _source_files(apt_dir: str) -> list[str]:
    """Return the default source file and source parts with APT-compatible names."""

    files: list[str] = []
    main_list = os.path.join(apt_dir, "sources.list")
    if os.path.isfile(main_list):
        files.append(main_list)

    source_dir = os.path.join(apt_dir, "sources.list.d")
    if os.path.isdir(source_dir):
        files.extend(
            os.path.join(source_dir, name)
            for name in sorted(os.listdir(source_dir))
            if _SOURCE_PART_NAME.fullmatch(name)
            and os.path.isfile(os.path.join(source_dir, name))
        )
    return files


def _parse_one_line_source(line: str, path: str, *, include_source: bool = False) -> Optional[AptSourceEntry]:
    stripped = line.strip()
    source_types = ("deb", "deb-src") if include_source else ("deb",)
    if not stripped or stripped.split(maxsplit=1)[0] not in source_types:
        return None
    try:
        tokens = shlex.split(stripped, comments=True)
    except ValueError:
        return None
    uri_index = 1
    if uri_index < len(tokens) and tokens[uri_index].startswith("["):
        while uri_index < len(tokens) and not tokens[uri_index].endswith("]"):
            uri_index += 1
        uri_index += 1
    if len(tokens) <= uri_index + 1:
        return None
    return AptSourceEntry(
        path=path,
        uri=tokens[uri_index],
        suite=tokens[uri_index + 1],
        components=tuple(tokens[uri_index + 2:]),
    )


def _deb822_stanzas(content: str) -> list[list[str]]:
    stanzas: list[list[str]] = []
    current: list[str] = []
    for line in content.splitlines(keepends=True):
        if not line.strip():
            if current:
                stanzas.append(current)
                current = []
        else:
            current.append(line)
    if current:
        stanzas.append(current)
    return stanzas


def _deb822_fields(stanza: list[str]) -> dict[str, list[str]]:
    fields: dict[str, list[str]] = {}
    current_key: Optional[str] = None
    for line in stanza:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if line[0].isspace() and current_key:
            fields[current_key].extend(stripped.split())
            continue
        key, separator, value = line.partition(":")
        if not separator:
            current_key = None
            continue
        current_key = key.strip().lower()
        fields[current_key] = value.strip().split()
    return fields


def _deb822_enabled(fields: dict[str, list[str]]) -> bool:
    value = " ".join(fields.get("enabled", [])).lower()
    return _DISABLED_DEB822_VALUE.fullmatch(value) is None


def _replace_deb822_fields(stanza: list[str], replacements: dict[str, list[str]]) -> list[str]:
    """Rewrite selected fields, including continuations, while retaining other lines."""
    output: list[str] = []
    replacing = False
    for line in stanza:
        if line.lstrip().startswith("#"):
            output.append(line)
        elif line[0].isspace():
            if not replacing:
                output.append(line)
        else:
            key, separator, _ = line.partition(":")
            values = replacements.get(key.strip().lower()) if separator else None
            replacing = values is not None
            output.append(line if values is None else f"{key}: {' '.join(values)}\n")
    return output


def _parse_deb822_stanza(stanza: list[str], path: str, *, include_source: bool = False) -> list[AptSourceEntry]:
    fields = _deb822_fields(stanza)
    if not _deb822_enabled(fields):
        return []
    source_types = {"deb", "deb-src"} if include_source else {"deb"}
    if not source_types.intersection(source_type.lower() for source_type in fields.get("types", [])):
        return []

    entries: list[AptSourceEntry] = []
    for uri in fields.get("uris", []):
        for suite in fields.get("suites", []):
            entries.append(
                AptSourceEntry(
                    path=path,
                    uri=uri,
                    suite=suite,
                    components=tuple(fields.get("components", [])),
                )
            )
    return entries


def parse_apt_sources(apt_dir: str = "/etc/apt") -> tuple[AptSourceEntry, ...]:
    """Parse active binary sources from classic and deb822 APT files."""

    validate_filesystem_path(apt_dir, must_exist=True)
    entries: list[AptSourceEntry] = []
    for path in _source_files(apt_dir):
        try:
            with open(path, encoding="utf-8") as file_obj:
                content = file_obj.read()
        except OSError:
            continue

        if path.endswith(".sources"):
            for stanza in _deb822_stanzas(content):
                entries.extend(_parse_deb822_stanza(stanza, path))
        else:
            for line in content.splitlines():
                entry = _parse_one_line_source(line, path)
                if entry is not None:
                    entries.append(entry)
    mirrors = {
        uri: _local_mirror_uri(uri, apt_dir)
        for uri in {entry.uri for entry in entries if entry.uri.startswith("mirror+file:")}
    }
    return tuple(replace(entry, mirror_uri=mirrors[entry.uri]) if mirrors.get(entry.uri) else entry
                 for entry in entries)


def _is_cdrom_uri(uri: str) -> bool:
    return uri.lower().startswith("cdrom:")


def _line_contains_active_cdrom(line: str) -> bool:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return False
    try:
        return any(_is_cdrom_uri(token) for token in shlex.split(stripped, comments=True))
    except ValueError:
        return False


def _official_host_and_path(uri: str) -> tuple[str, str] | None:
    try:
        parsed = urlparse(uri)
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return None
    return parsed.hostname.lower(), parsed.path.rstrip("/")


def _is_official_base_uri(uri: str) -> bool:
    host_and_path = _official_host_and_path(uri)
    return host_and_path in {
        ("deb.debian.org", "/debian"),
    }


def _is_official_security_uri(uri: str) -> bool:
    host_and_path = _official_host_and_path(uri)
    return host_and_path in {
        ("security.debian.org", ""),
        ("security.debian.org", "/debian-security"),
        ("deb.debian.org", "/debian-security"),
    }


def _local_mirror_uri(uri: str, apt_dir: str) -> str | None:
    """Resolve a plain, single-URL APT mirror list inside the configured tree."""
    mirror_dir = os.path.abspath(os.path.join(apt_dir, "mirrors"))
    try:
        parsed = urlparse(uri)
        path = parsed.path
        if (parsed.scheme != "mirror+file" or parsed.netloc or parsed.params or parsed.query or parsed.fragment
                or os.path.dirname(path) != mirror_dir or os.path.basename(path) in {".", ".."}):
            return None
        validate_filesystem_path(path)
        owner = os.stat(apt_dir).st_uid
        directory = os.lstat(mirror_dir)
        if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != owner or directory.st_mode & 0o022:
            return None
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), encoding="utf-8") as file_obj:
            info = os.fstat(file_obj.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_mode & 0o022:
                return None
            text = file_obj.read(16385)
    except (OSError, ValueError):
        return None
    if len(text) > 16384:
        return None
    mirrors = [line.strip() for line in text.splitlines() if line.strip() and not line.startswith("#")]
    if len(mirrors) != 1 or any(char.isspace() for char in mirrors[0]):
        return None  # Metadata can limit which packages or suites a mirror serves.
    return mirrors[0]


def official_debian_mirror(uri: str, apt_dir: str = "/etc/apt") -> str | None:
    """Resolve an APT mirror index to a public, credential-free review label."""
    target = _local_mirror_uri(uri.removesuffix("/"), apt_dir)
    if not target or not re.fullmatch(
        r"https?://(?:deb\.debian\.org/debian(?:-security)?|security\.debian\.org(?:/debian-security)?)/?",
        target,
    ):
        return None
    return target.rstrip("/")


def inspect_apt_sources(
    codename: str,
    apt_dir: str = "/etc/apt",
) -> AptSourceStatus:
    """Inspect the active APT sources for a specific Debian codename."""

    codename = validate_debian_codename(codename)
    entries = parse_apt_sources(apt_dir)
    return _source_status(codename, entries)


def _source_status(codename: str, entries: tuple[AptSourceEntry, ...]) -> AptSourceStatus:
    """Compute coverage from the entries that will survive a source replacement."""

    cdrom_sources = tuple(
        sorted({entry.path for entry in entries if _is_cdrom_uri(entry.uri)})
    )
    has_main = any(
        _is_official_base_uri(entry.archive_uri)
        and entry.suite == codename
        and "main" in entry.components
        for entry in entries
    )
    has_security = any(
        _is_official_security_uri(entry.archive_uri)
        and entry.suite == f"{codename}-security"
        and "main" in entry.components
        for entry in entries
    )
    return AptSourceStatus(
        codename=codename,
        entries=entries,
        cdrom_sources=cdrom_sources,
        has_official_base=has_main,
        has_official_security=has_security,
    )


def _is_stale_official_entry(entry: AptSourceEntry, codename: str, apt_dir: str) -> bool:
    """Return whether an official Debian entry targets another release."""

    uri = entry.uri
    if uri.startswith("mirror+file:"):
        uri = _local_mirror_uri(uri, apt_dir) or uri
    if _is_official_base_uri(uri):
        allowed_suites = {
            codename,
            f"{codename}-backports",
            f"{codename}-proposed-updates",
            f"{codename}-updates",
        }
        return entry.suite not in allowed_suites
    if _is_official_security_uri(uri):
        return entry.suite != f"{codename}-security"
    return False


def _components_for_managed_sources(entries: tuple[AptSourceEntry, ...]) -> tuple[str, ...]:
    """Preserve useful Debian components when creating a managed source."""

    components: list[str] = []
    seen: set[str] = set()
    for entry in entries:
        if not (
            _is_official_base_uri(entry.archive_uri)
            or _is_official_security_uri(entry.archive_uri)
            or _is_cdrom_uri(entry.uri)
        ):
            continue
        for component in entry.components:
            if not _DEBIAN_COMPONENT_PATTERN.fullmatch(component):
                continue
            if component not in seen:
                seen.add(component)
                components.append(component)
    if "main" not in seen:
        components.insert(0, "main")
    return tuple(components)


def debian_security_source() -> str | None:
    """Render the signed security suite for an isolated Debian APT transaction."""
    if read_os_release("/etc/os-release").get("ID", "").lower() != "debian":
        return None
    codename = get_debian_codename()
    keyring = _find_debian_archive_keyring()
    if keyring is None:
        raise RuntimeError("Debian archive keyring is unavailable")
    components = " ".join(_components_for_managed_sources(parse_apt_sources()))
    return (
        f"Types: deb\nURIs: {OFFICIAL_DEBIAN_SECURITY_MIRROR}\n"
        f"Suites: {codename}-security\nComponents: {components}\n"
        f"Signed-By: {keyring}\nCheck-Valid-Until: yes\nCheck-Date: yes\n"
    )


def configure_xrdp_backports(apt_dir: str = "/etc/apt") -> bool:
    """Prefer current Trixie backports for XRDP and xorgxrdp only."""
    entries = parse_apt_sources(apt_dir)
    suite = "trixie-backports"
    pin = os.path.join(apt_dir, "preferences.d", "basaltwater-xrdp.pref")
    files = {
        pin: f"Package: xrdp xorgxrdp\nPin: release o=Debian Backports,n={suite}\nPin-Priority: 991\n",
    }
    if not any(entry.suite == suite and "main" in entry.components
               and _is_official_base_uri(entry.archive_uri) for entry in entries):
        keyring = _find_debian_archive_keyring()
        if keyring is None:
            raise RuntimeError("Debian archive keyring is unavailable")
        source = os.path.join(apt_dir, "sources.list.d", "basaltwater-xrdp.sources")
        files[source] = (
            f"{MANAGED_SOURCE_MARKER}\n\nTypes: deb\nURIs: {OFFICIAL_DEBIAN_MIRROR}\n"
            f"Suites: {suite}\nComponents: main\nSigned-By: {keyring}\n"
        )
    missing = {}
    for path, content in files.items():
        if os.path.islink(path):
            raise RuntimeError(f"Refusing symlinked XRDP APT configuration: {path}")
        try:
            with open(path, encoding="utf-8") as current:
                if current.read() != content:
                    raise RuntimeError(f"Custom XRDP APT configuration requires review: {path}")
        except FileNotFoundError:
            missing[path] = content
    for path, content in missing.items():
        os.makedirs(os.path.dirname(path), mode=0o755, exist_ok=True)
        _write_text_atomically(path, content)
    return bool(missing)


def _without_stale_deb822_entries(stanza: list[str], path: str, codename: str, apt_dir: str) -> list[str]:
    entries = _parse_deb822_stanza(stanza, path, include_source=True)
    retained = [entry for entry in entries if not _is_stale_official_entry(entry, codename, apt_dir)]
    if len(retained) == len(entries):
        return stanza
    if not retained:
        return _comment_lines(stanza)

    # APT applies every suite to every URI in a stanza. Split adjacent URIs
    # only where their retained suites differ, preserving repository order.
    suites_by_uri: dict[str, list[str]] = {}
    for entry in retained:
        suites_by_uri.setdefault(entry.uri, []).append(entry.suite)
    output: list[str] = []
    for suites, group in groupby(suites_by_uri.items(), key=lambda item: item[1]):
        if output:
            output[-1] = output[-1].rstrip("\n") + "\n"
            output.append("\n")
        uris = [uri for uri, _ in group]
        output.extend(_replace_deb822_fields(stanza, {"uris": uris, "suites": suites}))
    return output


def _disable_stale_official_sources(apt_dir: str, codename: str) -> list[str]:
    """Disable active official Debian entries for older or alias suites."""

    changed_paths: list[str] = []
    for path in _source_files(apt_dir):
        with open(path, encoding="utf-8") as file_obj:
            content = file_obj.read()

        if path.endswith(".sources"):
            output: list[str] = []
            changed = False
            for stanza in _deb822_stanzas(content):
                replacement = _without_stale_deb822_entries(stanza, path, codename, apt_dir)
                changed |= replacement != stanza
                output.extend(replacement)
                output.append("\n")
            new_content = "".join(output)
        else:
            changed = False
            output = []
            for line in content.splitlines(keepends=True):
                entry = _parse_one_line_source(line, path, include_source=True)
                if entry is not None and _is_stale_official_entry(entry, codename, apt_dir):
                    output.append(f"# Disabled by basaltwater: {line}")
                    changed = True
                else:
                    output.append(line)
            new_content = "".join(output)

        if changed and new_content != content:
            _backup_file(path)
            _write_text_atomically(path, new_content)
            changed_paths.append(path)
    return changed_paths


def _backup_file(path: str) -> None:
    backup_path = f"{path}.basaltwater.bak"
    if os.path.lexists(backup_path):
        return
    info = os.stat(path)
    descriptor, temporary_path = tempfile.mkstemp(prefix=".basaltwater_apt_", dir=os.path.dirname(path))
    try:
        with os.fdopen(descriptor, "wb") as backup, open(path, "rb") as source:
            shutil.copyfileobj(source, backup)
            backup.flush()
            os.fchown(backup.fileno(), info.st_uid, info.st_gid)
            shutil.copystat(path, temporary_path)
            os.fsync(backup.fileno())
        try:
            os.link(temporary_path, backup_path)
        except FileExistsError:
            pass
    finally:
        os.unlink(temporary_path)


def _write_text_atomically(path: str, content: str) -> None:
    try:
        info = os.stat(path)
    except FileNotFoundError:
        write_text_atomic(path, content, mode=0o644)
    else:
        write_text_atomic(path, content, mode=stat.S_IMODE(info.st_mode), uid=info.st_uid, gid=info.st_gid)


def _comment_lines(lines: list[str]) -> list[str]:
    return [
        line if line.lstrip().startswith("#") else f"# Disabled by basaltwater: {line}"
        for line in lines
    ]


def _disable_cdrom_sources(apt_dir: str) -> list[str]:
    """Disable active CD-ROM source entries and return changed file paths."""

    changed_paths: list[str] = []
    for path in _source_files(apt_dir):
        with open(path, encoding="utf-8") as file_obj:
            content = file_obj.read()

        if path.endswith(".sources"):
            output: list[str] = []
            changed = False
            for stanza in _deb822_stanzas(content):
                fields = _deb822_fields(stanza)
                uris = fields.get("uris", [])
                has_active_cdrom = (
                    _deb822_enabled(fields)
                    and any(source_type.lower() in {"deb", "deb-src"}
                            for source_type in fields.get("types", []))
                    and any(_is_cdrom_uri(uri) for uri in uris)
                )
                if has_active_cdrom:
                    kept = [uri for uri in uris if ":" in uri and not _is_cdrom_uri(uri)]
                    output.extend(_replace_deb822_fields(stanza, {"uris": kept}) if kept else _comment_lines(stanza))
                    changed = True
                else:
                    output.extend(stanza)
                output.append("\n")
            new_content = "".join(output)
        else:
            changed = False
            output = []
            for line in content.splitlines(keepends=True):
                if _line_contains_active_cdrom(line):
                    output.append(f"# Disabled by basaltwater: {line}")
                    changed = True
                else:
                    output.append(line)
            new_content = "".join(output)

        if changed and new_content != content:
            _backup_file(path)
            _write_text_atomically(path, new_content)
            changed_paths.append(path)
    return changed_paths


def _managed_source_path(apt_dir: str) -> str:
    return os.path.join(apt_dir, "sources.list.d", MANAGED_SOURCE_FILENAME)


def _ensure_managed_sources(
    apt_dir: str,
    codename: str,
    components: tuple[str, ...],
    *,
    include_base: bool = True,
    include_security: bool = True,
) -> bool:
    source_dir = os.path.join(apt_dir, "sources.list.d")
    os.makedirs(source_dir, mode=0o755, exist_ok=True)
    path = _managed_source_path(apt_dir)
    keyring = _find_debian_archive_keyring()
    if keyring is None:
        raise RuntimeError("Debian archive keyring is unavailable")
    component_text = " ".join(components)
    stanzas = [
        f"{MANAGED_SOURCE_MARKER}. Do not edit; rerun basaltw after a Debian release change."
    ]
    if include_base:
        stanzas.append(
            f"""Types: deb
URIs: {OFFICIAL_DEBIAN_MIRROR}
Suites: {codename} {codename}-updates
Components: {component_text}
Signed-By: {keyring}"""
        )
    if include_security:
        stanzas.append(
            f"""Types: deb
URIs: {OFFICIAL_DEBIAN_SECURITY_MIRROR}
Suites: {codename}-security
Components: {component_text}
Signed-By: {keyring}"""
        )
    content = "\n\n".join(stanzas) + "\n"

    if os.path.exists(path):
        with open(path, encoding="utf-8") as file_obj:
            existing = file_obj.read()
        if MANAGED_SOURCE_MARKER not in existing:
            raise RuntimeError(
                f"APT source file already exists and is not managed by basaltwater: {path}"
            )
        if existing == content:
            return False
        _backup_file(path)
    _write_text_atomically(path, content)
    return True


def _remove_redundant_managed_source(
    apt_dir: str,
    status: AptSourceStatus,
) -> bool:
    """Remove our source file when other official sources already cover both suites."""

    path = _managed_source_path(apt_dir)
    if not os.path.isfile(path):
        return False
    try:
        with open(path, encoding="utf-8") as file_obj:
            managed_content = file_obj.read()
    except OSError:
        return False
    if MANAGED_SOURCE_MARKER not in managed_content:
        return False

    other_status = _source_status(
        status.codename,
        tuple(entry for entry in status.entries if entry.path != path),
    )
    if not (other_status.has_official_base and other_status.has_official_security):
        return False
    for entry in status.entries:
        if entry.path != path:
            continue
        official = _is_official_security_uri if _is_official_security_uri(entry.uri) else _is_official_base_uri
        if not official(entry.uri):
            return False
        covered_components = {
            component
            for other in other_status.entries
            if other.suite == entry.suite and official(other.archive_uri)
            for component in other.components
        }
        if not covered_components.issuperset(entry.components):
            return False

    _backup_file(path)
    os.unlink(path)
    return True


def ensure_debian_package_sources(
    apt_dir: str = "/etc/apt",
    os_release_path: str = "/etc/os-release",
) -> Optional[AptSourceStatus]:
    """Ensure a Debian install has current official remote package sources."""

    validate_filesystem_path(apt_dir, must_exist=True)
    release = read_os_release(os_release_path)
    if release.get("ID", "").lower() != "debian":
        return None

    codename = get_debian_codename(os_release_path)
    if _find_debian_archive_keyring() is None:
        raise RuntimeError(
            "Debian archive keyring is missing; expected "
            f"{DEBIAN_ARCHIVE_KEYRING_PGP} or {DEBIAN_ARCHIVE_KEYRING}. "
            "Install debian-archive-keyring before continuing"
        )

    initial_status = inspect_apt_sources(codename, apt_dir)
    components = _components_for_managed_sources(initial_status.entries)
    disabled_paths = _disable_cdrom_sources(apt_dir)
    stale_paths = _disable_stale_official_sources(apt_dir, codename)
    status = inspect_apt_sources(codename, apt_dir)
    removed_redundant_managed_source = _remove_redundant_managed_source(
        apt_dir,
        status,
    )
    if removed_redundant_managed_source:
        status = inspect_apt_sources(codename, apt_dir)
    added_managed_sources = False
    if not status.has_official_base or not status.has_official_security:
        # The managed file is replaced in full. Its current entries cannot
        # count as coverage supplied by files that survive that replacement.
        other_status = _source_status(
            codename,
            tuple(entry for entry in status.entries if entry.path != _managed_source_path(apt_dir)),
        )
        added_managed_sources = _ensure_managed_sources(
            apt_dir,
            codename,
            components,
            include_base=not other_status.has_official_base,
            include_security=not other_status.has_official_security,
        )
        status = inspect_apt_sources(codename, apt_dir)

    if status.cdrom_sources:
        raise RuntimeError(
            "Active CD-ROM APT sources remain in: "
            + ", ".join(status.cdrom_sources)
        )
    if not status.has_official_base or not status.has_official_security:
        raise RuntimeError(
            f"Could not configure official Debian {codename} and security APT sources"
        )

    if disabled_paths:
        print("  ✓ Disabled CD-ROM APT sources")
    if stale_paths:
        print("  ✓ Disabled stale official Debian APT sources")
    if removed_redundant_managed_source:
        print("  ✓ Removed redundant basaltwater Debian APT source")
    if added_managed_sources:
        print(f"  ✓ Added official Debian {codename} APT sources")
    else:
        print(f"  ✓ Official Debian {codename} APT sources detected")
    return status
