"""Reviewed AUR installation shared by CachyOS desktop software and T3."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import shutil

from common.cachyos_steps import _directory, _tool_path, installed_package_names
from lib.config import SetupConfig
from lib.diagnostic_redaction import redact_diagnostic_text
from lib.package_update_errors import (
    PackageUpdateFailure,
    classify_upstream_tool_failure,
    has_deferred_update,
    strip_pacman_sync_db_stderr,
)
from lib.remote_utils import CommandExecutionError, CommandTimeoutError, run
from lib.validation import validate_arch_package_name, validate_filesystem_path


_PACKAGE_VERSION = r"[0-9A-Za-z.+_:~-]+"
_PARU_UPDATE = re.compile(
    rf"(\S+)\s+{_PACKAGE_VERSION}\s+->\s+{_PACKAGE_VERSION}( \[ignored\])?"
)


class AurUpdateQueryError(RuntimeError):
    """Raised when an AUR helper cannot determine whether updates exist."""

    def __init__(self, message: str, *, failure: PackageUpdateFailure | None = None) -> None:
        super().__init__(message)
        self.failure = failure


def package_version(package: str) -> str | None:
    """Query package metadata without launching applications or self-updaters."""
    package = validate_arch_package_name(package)
    query = ["pacman", "-Q", "--", package]
    result = run(query, capture_output=True, check=False, timeout=15, env={**os.environ, "LC_ALL": "C"})
    parts = (result.stdout or "").split()
    unexpected_stderr = strip_pacman_sync_db_stderr(result.stderr or "")
    if (result.returncode == 1 and not parts
            and unexpected_stderr in ("", f"error: package '{package}' was not found")):
        # A failed targeted query alone cannot establish that it is safe to install.
        if package not in installed_package_names():
            return None
        reason = "pacman -Qq lists the package as installed but the targeted query could not find it"
    elif unexpected_stderr:
        reason = " ".join(redact_diagnostic_text(unexpected_stderr).split())[:400]
    elif result.returncode:
        reason = "the local package query failed"
    elif len(parts) != 2 or parts[0] != package or not re.fullmatch(_PACKAGE_VERSION, parts[1]):
        reason = f"expected exactly one installed version for {package}"
    else:
        return parts[1]
    raise RuntimeError(f"{shlex.join(query)} (exit {result.returncode}) — {reason}. "
                       "Check the local package database with pacman -Dk before retrying setup.")


def install_command(home: Path, package: str) -> list[str]:
    """Prefer Shelly when installed and reuse paru or yay on other workstations."""
    package = validate_arch_package_name(package)
    executable = shutil.which("shelly", path=_tool_path(home))
    if executable:
        helper = _package_owned_helper(executable)
        prepare_cache(home, package=package)
        return [helper, "install", "aur", package]
    for name in ("paru", "yay"):
        executable = shutil.which(name, path=_tool_path(home))
        if executable:
            return [_package_owned_helper(executable), "-S", "--aur", "--needed", "--", package]
    raise RuntimeError("Installing or checking AUR packages requires Shelly, paru, or yay. "
                       "Install a helper with sudo pacman -Syu --needed paru "
                       "or sudo pacman -Syu --needed shelly, then rerun setup.")


def _package_owned_helper(executable: str) -> str:
    """Do not run an unowned helper that shadows a package-managed AUR tool."""
    validate_filesystem_path(executable)
    if not os.path.isabs(executable):
        raise RuntimeError(f"AUR helper path must be absolute: {executable}")
    result = run(["pacman", "-Qqo", "--", executable], capture_output=True,
                 check=False, timeout=15)
    owners = (result.stdout or "").splitlines()
    if result.returncode or len(owners) != 1:
        raise RuntimeError(f"AUR helper is not owned by an installed pacman package: {executable}")
    try:
        validate_arch_package_name(owners[0].strip())
    except ValueError as exc:
        raise RuntimeError(f"AUR helper has invalid package ownership: {executable}") from exc
    return executable


def update_command(home: Path, package: str) -> list[str] | None:
    """Check the selected helper for updates without rebuilding current packages."""
    command = install_command(home, package)
    helper = command[0]
    name = Path(helper).name
    if name == "shelly":
        query = [helper, "list-updates", "aur", "--json"]
    elif name == "paru":
        # Quiet output drops the [ignored] marker, including for IgnoreGroup.
        query = [helper, "-Qua", "--color", "never", "--", package]
    else:
        query = [helper, "-Qua", "--quiet", "--color", "never", "--", package]
    failure: PackageUpdateFailure | None = None
    try:
        result = run(query, capture_output=True, check=False, timeout=120,
                     env={**os.environ, "LC_ALL": "C"} if name == "paru" else None)
        output = (result.stdout or "").strip()
        unexpected_stderr = strip_pacman_sync_db_stderr(result.stderr or "")
        # Pacman-compatible query commands return 1 for an empty result.
        if name != "shelly" and result.returncode == 1 and not output and not unexpected_stderr:
            return None
        if result.returncode:
            combined = "\n".join(part for part in (result.stderr, result.stdout) if part)
            failure = classify_upstream_tool_failure("aur", package, combined, result.returncode)
            raise ValueError(f"helper exited with status {result.returncode}")
        if name == "shelly":
            records = json.loads(output)
            if not isinstance(records, list) or any(not isinstance(item, dict) for item in records):
                raise ValueError("expected a JSON update list")
            packages = [validate_arch_package_name(item["Name"]) for item in records]
        elif name == "paru":
            match = _PARU_UPDATE.fullmatch(output)
            if match is None or match[1] != package:
                raise ValueError("expected an update record for the selected package")
            packages = [] if match[2] else [package]
        else:
            packages = [validate_arch_package_name(line) for line in output.splitlines()]
    except CommandTimeoutError as exc:
        failure = classify_upstream_tool_failure("aur", package, exc.stderr or "", timed_out=True)
        raise AurUpdateQueryError(
            f"Cannot check AUR updates for {package}; retry as your desktop user: "
            f"{shlex.join(query)}. Resolve the helper error before rerunning setup.",
            failure=failure,
        ) from exc
    except (CommandExecutionError, ValueError, KeyError, TypeError) as exc:
        if isinstance(exc, CommandExecutionError) and failure is None:
            failure = classify_upstream_tool_failure("aur", package, exc.stderr or "", exc.returncode)
        raise AurUpdateQueryError(
            f"Cannot check AUR updates for {package}; retry as your desktop user: "
            f"{shlex.join(query)}. Resolve the helper error before rerunning setup.",
            failure=failure,
        ) from exc
    if package not in packages:
        return None
    return [helper, "update", "aur", package] if name == "shelly" else command


def prepare_cache(home: Path, *, package: str | None = None, create: bool = False) -> None:
    """Prepare user-owned caches before Shelly elevates and runs Git as us.

    Shelly 3.1.6 creates its cache as root, then drops privileges for Git.
    Check both XDG and default locations because elevation may drop XDG.
    Existing caches are never deleted, chowned, or recursively repaired.
    """
    if package is not None:
        package = validate_arch_package_name(package)
    roots = [home / ".cache"]
    configured = os.environ.get("XDG_CACHE_HOME", "")
    if configured and Path(configured).is_absolute() and Path(configured) not in roots:
        roots.append(Path(configured))
    for root in roots:
        cache = root / "Shelly"
        validate_filesystem_path(str(cache))
        existing = Path(cache.anchor)
        for path in reversed((cache, *cache.parents)):
            if path.is_symlink() or (path.exists() and not path.is_dir()):
                raise ValueError(f"Unsafe Shelly AUR cache directory: {path}")
            if path.exists():
                existing = path
                if not os.access(path, os.X_OK):
                    break  # Report this parent before inspecting its children.
        # The nearest existing parent must let this account create missing
        # directories. Checking this in preflight avoids a late opaque failure.
        if not os.access(existing, os.W_OK | os.X_OK) or (
            existing == cache and existing.stat().st_uid != os.getuid()
        ):
            raise RuntimeError(
                f"Shelly AUR cache is not writable/owned by this user: {existing}. "
                f"Inspect with: ls -ld -- {shlex.quote(str(existing))}. "
                "Repair that directory's ownership/permissions before retrying; "
                "a root-owned Shelly cache can cause its generic download error."
            )
        if package is not None:
            checkout = cache / package
            for path in (checkout, checkout / ".git"):
                if path.is_symlink() or (path.exists() and not path.is_dir()):
                    raise ValueError(f"Unsafe Shelly AUR checkout directory: {path}")
                if path.exists() and (path.stat().st_uid != os.getuid() or
                                      not os.access(path, os.W_OK | os.X_OK)):
                    raise RuntimeError(
                        f"Shelly AUR checkout is not writable/owned by this user: {path}. "
                        f"Inspect with: ls -ld -- {shlex.quote(str(checkout))} "
                        f"{shlex.quote(str(checkout / '.git'))}. "
                        "A root-owned checkout can cause Git's dubious ownership error "
                        "even when the Shelly cache parent is user-owned. Repair only "
                        "the affected checkout after inspection; see "
                        "docs/workstations/cachyos-maintenance.md (AUR download failures)."
                    )
        if create:
            _directory(cache)


def install_package(command: list[str], home: Path, *, config: SetupConfig) -> None:
    # Even a targeted AUR build can pull repository dependencies from a
    # refreshed sync database after the full upgrade failed.
    if has_deferred_update(config, "system_packages"):
        raise RuntimeError(
            f"Cannot install {command[-1]} from the AUR while the CachyOS upgrade is deferred. "
            "Resolve the pacman error, run sudo pacman -Syu, and rerun setup."
        )
    shelly = Path(command[0]).name == "shelly"
    if shelly:
        prepare_cache(home, package=command[-1], create=True)
    try:
        # Keep stdin/stdout/stderr attached for review, build, and sudo prompts.
        run(command, interactive=True)
    except (CommandExecutionError, CommandTimeoutError) as exc:
        details = (
            "\nShelly may omit Git's underlying clone/pull error. Check cache "
            "ownership and the configured source with `shelly config get AurUrl`; "
            "see docs/workstations/cachyos.md (AUR download failures) for a Git-only probe. "
            "Shelly logs: /var/log/shelly.log or "
            "${XDG_STATE_HOME:-$HOME/.local/state}/shelly/shelly.log."
        ) if shelly else ""
        raise RuntimeError(
            f"AUR installation failed: {exc}\n"
            f"Retry as your desktop user: {shlex.join(command)}{details}"
        ) from exc
