"""Classify upstream and expected package/tool update failures during setup."""

from __future__ import annotations

from dataclasses import dataclass
import os
import re
from typing import Any, Literal


UpdateManager = Literal["pacman", "apt", "aur", "agent", "tool"]

_DEFERRED_UPDATES_ATTR = "_basaltwater_deferred_updates"
_REPO_NAME_PATTERN = re.compile(r"^[A-Za-z0-9@_+.-]{1,64}$")

# Sync-database validation lines emitted by libalpm to stderr even during
# read-only local queries (-Q / -Qq / -Qqo) when a previously synced .db/.sig
# pair in /var/lib/pacman/sync/ is invalid or missing.
_PACMAN_SYNC_DB_STDERR_LINES = (
    re.compile(
        r'^error:\s+([A-Za-z0-9@_+.-]{1,64}):\s+signature from\s+"[^"]+"\s+is\s+'
        r"(?:invalid|unknown trust|marginal trust|expired)\s*$",
        re.IGNORECASE,
    ),
    re.compile(
        r'^error:\s+([A-Za-z0-9@_+.-]{1,64}):\s+key\s+"[0-9A-Fa-f]{8,64}"\s+is\s+'
        r"(?:unknown|disabled|revoked)\s*$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^error:\s+([A-Za-z0-9@_+.-]{1,64}):\s+missing required signature\s*$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^error:\s+database\s+'([A-Za-z0-9@_+.-]{1,64})'\s+is not valid\s*"
        r"\(.+\)\s*$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^warning:\s+database file for\s+'([A-Za-z0-9@_+.-]{1,64})'\s+does not exist\b.*$",
        re.IGNORECASE,
    ),
)

_PACMAN_PRIVILEGE_PATTERNS = (
    re.compile(r"\bsudo:\s*(?:a password is required|no tty present|3 incorrect password attempts|sorry, try again)", re.I),
    re.compile(r"\bis not in the sudoers file\b", re.I),
    re.compile(r'\bno new privileges\b', re.I),
    re.compile(r"\byou cannot perform this operation unless you are root\b", re.I),
    re.compile(r"\beffective uid is not 0\b", re.I),
)
_PACMAN_DISK_SPACE_PATTERNS = (
    re.compile(r"\bnot enough free disk space\b", re.I),
    re.compile(r"\bPartition\s+\S+\s+too full\b", re.I),
    re.compile(r"\bNo space left on device\b", re.I),
)
_PACMAN_LOCAL_DB_PATTERNS = (
    re.compile(r"\bfailed to initialize alpm library\b", re.I),
    re.compile(r"\bcould not open file\s+/var/lib/pacman/local\b", re.I),
    re.compile(r"\blocal database is inconsistent\b", re.I),
)
_PACMAN_LOCK_PATTERNS = (
    re.compile(r"\bunable to lock database\b", re.I),
    re.compile(r"\bcould not lock database\b", re.I),
    re.compile(r"/var/lib/pacman/db\.lck\b"),
)
_PACMAN_MIRROR_SIGNATURE_REPO_PATTERNS = (
    re.compile(
        r'error:\s+([A-Za-z0-9@_+.-]{1,64}):\s+signature from\s+"[^"]+"\s+is\s+'
        r"(?:invalid|unknown trust|marginal trust|expired)",
        re.I,
    ),
    re.compile(
        r"database\s+'([A-Za-z0-9@_+.-]{1,64})'\s+is not valid\s*\(.+(?:PGP signature|corrupted)",
        re.I,
    ),
    re.compile(
        r"error:\s+([A-Za-z0-9@_+.-]{1,64}):\s+missing required signature",
        re.I,
    ),
    re.compile(
        r'error:\s+([A-Za-z0-9@_+.-]{1,64}):\s+key\s+"[0-9A-Fa-f]{8,64}"\s+is\s+'
        r"(?:unknown|disabled|revoked)",
        re.I,
    ),
)
_PACMAN_MIRROR_SIGNATURE_GENERIC = (
    re.compile(r"failed to synchronize all databases\s*\(.+(?:PGP signature|invalid or corrupted database)", re.I),
)
_PACMAN_PACKAGE_SIGNATURE_PATTERNS = (
    re.compile(r"invalid or corrupted package\s*\((?:PGP signature|checksum)\)", re.I),
    re.compile(r'signature from\s+"[^"]+"\s+is\s+(?:invalid|unknown trust|marginal trust|expired)', re.I),
    re.compile(r"File\s+/var/cache/pacman/pkg/\S+\s+is corrupted", re.I),
    re.compile(r"PGP signature could not be verified", re.I),
    re.compile(r"could not be looked up remotely", re.I),
)
_PACMAN_CONFLICT_PATTERNS = (
    re.compile(r"\bcould not satisfy dependencies\b", re.I),
    re.compile(r"\bbreaks dependency\b", re.I),
    re.compile(r"\bunresolvable package conflicts\b", re.I),
    re.compile(r"\bare in conflict\b", re.I),
    re.compile(r"\bexists in filesystem\b", re.I),
    re.compile(r"\bfailed to commit transaction\s*\(conflicting files\)", re.I),
    re.compile(r"\bfailed to prepare transaction\b", re.I),
)
_PACMAN_NETWORK_PATTERNS = (
    re.compile(r"\bfailed retrieving file\b", re.I),
    re.compile(r"\bCould not resolve host\b", re.I),
    re.compile(r"\bTemporary failure in name resolution\b", re.I),
    re.compile(r"\b(?:Connection|Operation|Resolving|SSL connection)\s+timed out\b", re.I),
    re.compile(r"\bFailed to connect to\b", re.I),
    re.compile(r"\bThe requested URL returned error:\s*(?:404|408|429|500|502|503|504)\b", re.I),
    re.compile(r"\bfailed to synchronize all databases\b", re.I),
    re.compile(r"\bfailed to update\s+[A-Za-z0-9@_+.-]+\b", re.I),
    re.compile(r"\bfailed to commit transaction\s*\((?:download library error|failed to retrieve some files)\)", re.I),
    re.compile(r"\bdownload library error\b", re.I),
    re.compile(r"\bfailed to retrieve some files\b", re.I),
)

_APT_DISK_SPACE_PATTERNS = (
    re.compile(r"\bYou don't have enough free space\b", re.I),
    re.compile(r"\bNo space left on device\b", re.I),
)
_APT_LOCAL_STATE_PATTERNS = (
    re.compile(r"\bdpkg was interrupted\b", re.I),
    re.compile(r"\bdpkg --configure -a\b", re.I),
    re.compile(r"\bSub-process /usr/bin/dpkg returned an error code\b", re.I),
    re.compile(r"\bTry 'apt --fix-broken install'\b", re.I),
)
_APT_LOCK_PATTERNS = (
    re.compile(r"\bCould not get lock\b", re.I),
    re.compile(r"\bUnable to acquire the dpkg frontend lock\b", re.I),
    re.compile(r"\bUnable to lock directory\b", re.I),
    re.compile(r"\bWaiting for cache lock\b", re.I),
)
_APT_HASH_MISMATCH_PATTERNS = (
    re.compile(r"\bHash Sum mismatch\b", re.I),
    re.compile(r"\bFile has unexpected size\b", re.I),
    re.compile(r"\bMirror sync in progress\b", re.I),
)
_APT_SIGNATURE_PATTERNS = (
    re.compile(r"\bThe following signatures were invalid\b", re.I),
    re.compile(r"\bThe following signatures couldn't be verified\b", re.I),
    re.compile(r"\b(?:NO_PUBKEY|EXPKEYSIG|BADSIG)\b"),
    re.compile(r"\bis not signed\b", re.I),
    re.compile(r"\bRelease file for\b.*\bis (?:expired|not valid yet)\b", re.I),
    re.compile(r"\bInRelease\b.*\bsignature\b", re.I),
)
_APT_AUTH_PATTERNS = (
    re.compile(r"\b401\s+Unauthorized\b", re.I),
    re.compile(r"\b403\s+Forbidden\b", re.I),
)
_APT_CONFLICT_PATTERNS = (
    re.compile(r"\bPackages need to be removed but remove is disabled\b", re.I),
    re.compile(r"\bThe following packages have unmet dependencies\b", re.I),
    re.compile(r"\byou have held broken packages\b", re.I),
)
_APT_NETWORK_PATTERNS = (
    re.compile(r"\bFailed to fetch\b", re.I),
    re.compile(r"\bTemporary failure resolving\b", re.I),
    re.compile(r"\bCould not resolve\b", re.I),
    re.compile(r"\bUnable to connect to\b", re.I),
    re.compile(r"\bConnection (?:failed|timed out|refused)\b", re.I),
    re.compile(r"\bSome index files failed to download\b", re.I),
    re.compile(r"\b(?:404\s+Not Found|408\s+Request Timeout|429\s+Too Many Requests|500\s+Internal Server Error|502\s+Bad Gateway|503\s+Service Unavailable|504\s+Gateway Timeout)\b", re.I),
    re.compile(r"\bUnable to fetch some archives\b", re.I),
)

_GENERIC_UPSTREAM_NETWORK_PATTERNS = (
    re.compile(r"\b(?:EAI_AGAIN|ENOTFOUND|ETIMEDOUT|ECONNREFUSED|ECONNRESET|EHOSTUNREACH|ENETUNREACH)\b"),
    re.compile(r"\b(?:E408|E429|E500|E502|E503|E504)\b"),
    re.compile(r"\bCould not resolve host\b", re.I),
    re.compile(r"\bTemporary failure in name resolution\b", re.I),
    re.compile(r"\b(?:Connection|Operation|Resolving|Read)\s+timed out\b", re.I),
    re.compile(r"\bFailed to connect to\b", re.I),
    re.compile(r"\b(?:500|502|503|504|429)\s+(?:Internal Server Error|Bad Gateway|Service Unavailable|Gateway Timeout|Too Many Requests)\b", re.I),
    re.compile(r"\bThe requested URL returned error:\s*(?:408|429|500|502|503|504)\b", re.I),
    re.compile(r"\bcurl:\s*\((?:6|7|22|28|35|52|56)\)", re.I),
    re.compile(r"\bnetwork\s+(?:error|is unreachable)\b", re.I),
    re.compile(r"\brequest to https?://\S+ failed\b", re.I),
    re.compile(r"\bservice unavailable\b", re.I),
    re.compile(r"\bbad gateway\b", re.I),
    re.compile(r"\bgateway timeout\b", re.I),
    re.compile(r"\btoo many requests\b", re.I),
)


@dataclass(frozen=True)
class PackageUpdateFailure:
    """Structured classification of an update command failure."""

    manager: UpdateManager
    category: str
    upstream: bool
    recoverable: bool
    summary: str
    guidance: str
    affected: tuple[str, ...] = ()

    def notification_summary(self) -> str:
        """Return a short, secret-safe line suitable for notifications."""
        return self.summary


@dataclass(frozen=True)
class DeferredUpdate:
    """One update step deferred during a setup run so later steps can proceed."""

    scope: str
    step: str
    failure: PackageUpdateFailure


def _any_match(patterns: tuple[re.Pattern[str], ...], text: str) -> bool:
    return any(pattern.search(text) for pattern in patterns)


def extract_invalid_pacman_sync_repos(stderr: str) -> tuple[str, ...]:
    """Return validated repository names from libalpm sync-DB signature errors."""
    repos: list[str] = []
    for raw_line in (stderr or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        for pattern in _PACMAN_SYNC_DB_STDERR_LINES:
            match = pattern.fullmatch(line)
            if match:
                repo = match.group(1)
                if _REPO_NAME_PATTERN.fullmatch(repo) and repo not in repos:
                    repos.append(repo)
                break
    return tuple(repos)


def untranslated_environment() -> dict[str, str]:
    """Return an environment for package commands whose output is classified.

    The patterns here match untranslated messages. Keep UTF-8: in the plain C
    locale, libarchive cannot convert non-ASCII file names, so pacman abandons
    any transaction with a package that contains one. Sudo's default env_check
    list keeps both variables for a package manager run through sudo.
    """
    return {**os.environ, "LC_ALL": "C.UTF-8", "LANGUAGE": "C"}


def strip_pacman_sync_db_stderr(stderr: str) -> str:
    """Remove only known libalpm sync-DB validation lines emitted on local queries.

    Any unrecognized error line is preserved so genuine local database or
    command failures continue to fail closed.
    """
    remaining: list[str] = []
    for raw_line in (stderr or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if any(pattern.fullmatch(line) for pattern in _PACMAN_SYNC_DB_STDERR_LINES):
            continue
        remaining.append(raw_line)
    return "\n".join(remaining)


def classify_pacman_failure(output: str, returncode: int) -> PackageUpdateFailure:
    """Classify a failed pacman upgrade into local-fatal vs expected/upstream cases."""
    text = output or ""
    if _any_match(_PACMAN_PRIVILEGE_PATTERNS, text):
        return PackageUpdateFailure(
            manager="pacman",
            category="privilege",
            upstream=False,
            recoverable=False,
            summary="CachyOS system upgrade could not elevate privileges with sudo",
            guidance="Verify sudo access in an interactive KDE terminal and rerun setup.",
        )
    if _any_match(_PACMAN_DISK_SPACE_PATTERNS, text):
        return PackageUpdateFailure(
            manager="pacman",
            category="disk_space",
            upstream=False,
            recoverable=False,
            summary="CachyOS system upgrade failed due to insufficient disk space",
            guidance="Free disk space on the affected filesystem and rerun setup.",
        )
    if _any_match(_PACMAN_LOCAL_DB_PATTERNS, text):
        return PackageUpdateFailure(
            manager="pacman",
            category="local_database",
            upstream=False,
            recoverable=False,
            summary="Pacman local package database could not be opened",
            guidance="Inspect /var/lib/pacman/local and pacman health before rerunning setup.",
        )
    if _any_match(_PACMAN_LOCK_PATTERNS, text):
        return PackageUpdateFailure(
            manager="pacman",
            category="database_locked",
            upstream=False,
            recoverable=True,
            summary="Pacman database is locked by another package operation",
            guidance=(
                "Wait for any running package manager (pacman, cachy-update, Octopi) to finish, "
                "or verify /var/lib/pacman/db.lck is stale before running sudo pacman -Syu."
            ),
        )

    repos: list[str] = []
    for pattern in _PACMAN_MIRROR_SIGNATURE_REPO_PATTERNS:
        for match in pattern.finditer(text):
            repo = match.group(1)
            if _REPO_NAME_PATTERN.fullmatch(repo) and repo not in repos:
                repos.append(repo)
    if repos or _any_match(_PACMAN_MIRROR_SIGNATURE_GENERIC, text):
        affected = tuple(repos)
        repo_detail = f" ({', '.join(affected)})" if affected else ""
        return PackageUpdateFailure(
            manager="pacman",
            category="mirror_signature",
            upstream=True,
            recoverable=True,
            summary=f"Upstream CachyOS/Arch repository signature check failed{repo_detail}",
            guidance=(
                "This commonly happens when an out-of-sync or CDN-cached mirror serves mismatched "
                ".db and .db.sig files (or when local keyrings are outdated). Inspect the top mirror "
                "in /etc/pacman.d/cachyos*-mirrorlist (or run sudo cachyos-rate-mirrors), clear "
                "affected sync files under /var/lib/pacman/sync/, and run sudo pacman -Syyu. "
                "If multiple healthy mirrors fail, refresh cachyos-keyring and archlinux-keyring."
            ),
            affected=affected,
        )
    if _any_match(_PACMAN_PACKAGE_SIGNATURE_PATTERNS, text):
        return PackageUpdateFailure(
            manager="pacman",
            category="package_signature",
            upstream=True,
            recoverable=True,
            summary="Upstream package signature, checksum, or keyring verification failed",
            guidance=(
                "Switch to a healthy mirror or update keyrings "
                "(sudo pacman -Sy archlinux-keyring cachyos-keyring), then run sudo pacman -Syu."
            ),
        )
    if _any_match(_PACMAN_CONFLICT_PATTERNS, text):
        return PackageUpdateFailure(
            manager="pacman",
            category="package_conflict",
            upstream=True,
            recoverable=True,
            summary="Upstream package dependency or file conflict requires interactive review",
            guidance=(
                "Run sudo pacman -Syu interactively to review the conflict "
                "(for example, an AUR package holding an older shared library or an upstream package transition)."
            ),
        )
    if _any_match(_PACMAN_NETWORK_PATTERNS, text):
        return PackageUpdateFailure(
            manager="pacman",
            category="mirror_network",
            upstream=True,
            recoverable=True,
            summary="Upstream package mirror or network synchronization failed",
            guidance=(
                "Check DNS, network access, and mirror health (for example with sudo cachyos-rate-mirrors), "
                "then run sudo pacman -Syu."
            ),
        )
    return PackageUpdateFailure(
        manager="pacman",
        category="unknown",
        upstream=False,
        recoverable=True,
        summary=f"CachyOS system upgrade failed (exit status {returncode})",
        guidance="Inspect the pacman output above and run sudo pacman -Syu locally.",
    )


def classify_apt_failure(output: str, returncode: int) -> PackageUpdateFailure:
    """Classify a failed APT update/upgrade into local-fatal vs expected/upstream cases."""
    text = output or ""
    if _any_match(_APT_DISK_SPACE_PATTERNS, text):
        return PackageUpdateFailure(
            manager="apt",
            category="disk_space",
            upstream=False,
            recoverable=False,
            summary="APT package operation failed due to insufficient disk space",
            guidance="Free disk space on the affected filesystem and rerun setup.",
        )
    if _any_match(_APT_LOCAL_STATE_PATTERNS, text):
        return PackageUpdateFailure(
            manager="apt",
            category="local_package_state",
            upstream=False,
            recoverable=False,
            summary="Local dpkg/APT package state requires repair",
            guidance="Run dpkg --configure -a and apt-get install -f locally before rerunning setup.",
        )
    if _any_match(_APT_LOCK_PATTERNS, text):
        return PackageUpdateFailure(
            manager="apt",
            category="database_locked",
            upstream=False,
            recoverable=True,
            summary="APT/dpkg database is locked by another package operation",
            guidance="Wait for unattended-upgrades or another APT operation to finish, then rerun APT updates.",
        )
    if _any_match(_APT_HASH_MISMATCH_PATTERNS, text):
        return PackageUpdateFailure(
            manager="apt",
            category="mirror_hash_mismatch",
            upstream=True,
            recoverable=True,
            summary="Upstream APT mirror hash or size mismatch (mirror sync in progress)",
            guidance="Retry apt-get update && apt-get upgrade once the upstream mirror finishes syncing.",
        )
    if _any_match(_APT_SIGNATURE_PATTERNS, text):
        return PackageUpdateFailure(
            manager="apt",
            category="mirror_signature",
            upstream=True,
            recoverable=True,
            summary="Upstream APT repository signature or release metadata verification failed",
            guidance="Check upstream repository status, system clock, and archive keyrings, then rerun apt-get update.",
        )
    if _any_match(_APT_AUTH_PATTERNS, text):
        return PackageUpdateFailure(
            manager="apt",
            category="repository_auth",
            upstream=True,
            recoverable=True,
            summary="APT repository denied access (HTTP 401/403)",
            guidance="Verify repository credentials, subscription status, or enabled sources in /etc/apt/sources.list.d/.",
        )
    if _any_match(_APT_CONFLICT_PATTERNS, text):
        return PackageUpdateFailure(
            manager="apt",
            category="package_conflict",
            upstream=True,
            recoverable=True,
            summary="Upstream APT dependency or package-removal constraint blocked non-interactive upgrade",
            guidance="Review apt-get upgrade output locally to resolve held packages or an upstream transition.",
        )
    if _any_match(_APT_NETWORK_PATTERNS, text):
        return PackageUpdateFailure(
            manager="apt",
            category="mirror_network",
            upstream=True,
            recoverable=True,
            summary="Upstream APT mirror or network fetch failed",
            guidance="Check DNS, network connectivity, and configured APT mirrors, then rerun apt-get update && apt-get upgrade.",
        )
    return PackageUpdateFailure(
        manager="apt",
        category="unknown",
        upstream=False,
        recoverable=True,
        summary=f"APT package update/upgrade failed (exit status {returncode})",
        guidance="Inspect the APT output above and rerun apt-get update && apt-get upgrade locally.",
    )


def classify_upstream_tool_failure(
    manager: UpdateManager,
    tool_label: str,
    output: str,
    returncode: int | None = None,
    *,
    timed_out: bool = False,
) -> PackageUpdateFailure | None:
    """Return a recoverable failure when output/timeout indicates an upstream outage."""
    text = output or ""
    if timed_out or _any_match(_GENERIC_UPSTREAM_NETWORK_PATTERNS, text):
        reason = "timed out" if timed_out else "encountered an upstream network or registry error"
        return PackageUpdateFailure(
            manager=manager,
            category="upstream_network",
            upstream=True,
            recoverable=True,
            summary=f"Upstream update for {tool_label} {reason}",
            guidance=f"Existing {tool_label} installation was kept. Retry updating {tool_label} once upstream access recovers.",
        )
    if manager == "aur" and extract_invalid_pacman_sync_repos(text):
        repos = extract_invalid_pacman_sync_repos(text)
        return PackageUpdateFailure(
            manager="aur",
            category="mirror_signature",
            upstream=True,
            recoverable=True,
            summary=f"AUR update check for {tool_label} was blocked by an invalid pacman sync database ({', '.join(repos)})",
            guidance=(
                f"Existing {tool_label} installation was kept. Repair the affected pacman mirror/sync database "
                "and rerun setup to check for AUR updates."
            ),
            affected=repos,
        )
    return None


def record_deferred_update(
    config: Any,
    *,
    scope: str,
    step: str,
    failure: PackageUpdateFailure,
) -> DeferredUpdate:
    """Attach a transient deferred-update entry to the active SetupConfig."""
    entry = DeferredUpdate(scope=scope, step=step, failure=failure)
    if config is not None:
        current = getattr(config, _DEFERRED_UPDATES_ATTR, None)
        if not isinstance(current, list):
            current = []
            setattr(config, _DEFERRED_UPDATES_ATTR, current)
        current.append(entry)
    return entry


def deferred_updates(config: Any) -> tuple[DeferredUpdate, ...]:
    """Return deferred updates recorded on this SetupConfig during the active run."""
    if config is None:
        return ()
    current = getattr(config, _DEFERRED_UPDATES_ATTR, None)
    return tuple(current) if isinstance(current, list) else ()


def has_deferred_update(config: Any, scope: str) -> bool:
    """Return whether the active setup run already deferred ``scope``."""
    return any(item.scope == scope for item in deferred_updates(config))


def format_deferred_update_warning(
    failure: PackageUpdateFailure,
    *,
    continuing_detail: str = "Continuing setup with existing installed software; other updates will still run.",
) -> tuple[str, str]:
    """Return (warning_line, guidance_line) suitable for live output and Run notes."""
    warning = f"  ⚠ {failure.summary}. {continuing_detail}"
    guidance = f"    Recovery: {failure.guidance}"
    return warning, guidance
