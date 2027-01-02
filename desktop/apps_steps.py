"""Desktop and workstation setup steps."""

from __future__ import annotations

import os
import shlex
import tempfile

from lib.atomic_io import write_text_atomic
from lib.config import SetupConfig
from lib.machine_state import is_container
from lib.maintenance_defaults import APT_LOCK_OPTIONS, APT_UPDATE_OPTIONS
from lib.remote_utils import install_package, is_package_installed, missing_packages, run
from lib.validation import validate_filesystem_path


FLATPAK_REMOTE = "flathub"
DEBIAN_MEDIA_APPS = (
    ("install_inkscape", "Inkscape", "inkscape"),
    ("install_gimp", "GIMP", "gimp"),
    ("install_krita", "Krita", "krita"),
    ("install_audacity", "Audacity", "audacity"),
    ("install_musescore", "MuseScore", "musescore3"),
    ("install_shotcut", "Shotcut", "shotcut"),
)
MICROSOFT_KEY_URL = "https://packages.microsoft.com/keys/microsoft.asc"
MICROSOFT_KEY_FINGERPRINT = "BC528686B50D79E339D3721CEB3E94ADBE1229CF"
VSCODE_KEYRING = "/usr/share/keyrings/basaltwater-microsoft.gpg"
VSCODE_SOURCES = "/etc/apt/sources.list.d/basaltwater-vscode.sources"
VSCODE_SOURCE_CONTENT = f"""Types: deb
URIs: https://packages.microsoft.com/repos/code
Suites: stable
Components: main
Architectures: amd64 arm64 armhf
Signed-By: {VSCODE_KEYRING}
"""


def is_flatpak_installed() -> bool:
    """Check if flatpak is installed."""
    result = run("which flatpak", check=False)
    return result.returncode == 0


def is_flatpak_app_installed(app_id: str, *, system: bool = False) -> bool:
    """Check the selected Flatpak installation, including on a fresh target."""
    args = ["flatpak", "list", *(["--system"] if system else []), "--app", "--columns=application"]
    try:
        result = run(args, check=False, capture_output=True)
    except FileNotFoundError:
        return False
    return result.returncode == 0 and app_id in result.stdout.splitlines()


def update_system_flatpak(app_id: str, *, config: SetupConfig | None = None) -> None:
    """Update the selected system app using its installed branch and origin."""
    from lib.package_update_errors import (
        classify_upstream_tool_failure,
        format_deferred_update_warning,
        record_deferred_update,
    )
    from lib.remote_utils import CommandTimeoutError

    try:
        result = run(
            ["flatpak", "update", "--system", "--app", "-y", "--", app_id],
            check=False,
            tee_output=True,
        )
    except CommandTimeoutError as exc:
        if is_flatpak_app_installed(app_id, system=True):
            failure = classify_upstream_tool_failure(
                "tool",
                f"Flatpak app {app_id}",
                exc.stderr or "",
                timed_out=True,
            )
            if failure is not None:
                record_deferred_update(
                    config,
                    scope=f"flatpak:{app_id}",
                    step=f"Updating Flatpak app {app_id}",
                    failure=failure,
                )
                warning, guidance = format_deferred_update_warning(
                    failure,
                    continuing_detail=f"Continuing setup with existing Flatpak app {app_id}.",
                )
                print(warning, flush=True)
                print(guidance, flush=True)
                return
        raise RuntimeError(f"Flatpak update failed for {app_id}") from exc
    if result.returncode:
        if is_flatpak_app_installed(app_id, system=True):
            combined = "\n".join(
                part for part in (getattr(result, "stderr", "") or "", getattr(result, "stdout", "") or "")
                if part
            )
            failure = classify_upstream_tool_failure(
                "tool",
                f"Flatpak app {app_id}",
                combined,
                result.returncode,
            )
            if failure is not None:
                record_deferred_update(
                    config,
                    scope=f"flatpak:{app_id}",
                    step=f"Updating Flatpak app {app_id}",
                    failure=failure,
                )
                warning, guidance = format_deferred_update_warning(
                    failure,
                    continuing_detail=f"Continuing setup with existing Flatpak app {app_id}.",
                )
                print(warning, flush=True)
                print(guidance, flush=True)
                return
        raise RuntimeError(f"Flatpak update failed for {app_id}")
    if not is_flatpak_app_installed(app_id, system=True):
        raise RuntimeError(f"Flatpak update failed for {app_id}")
    print(f"  ✓ {app_id} refreshed via Flatpak")


def install_flatpak_if_needed() -> bool:
    """Ensure Flatpak and the system Flathub remote are available.
    
    Returns:
        True if Flatpak and Flathub are available, False if preparation failed.
    """
    if is_container():
        print("  ⚠ Warning: Flatpak typically does not work well in unprivileged containers")
        print("    Consider using --machine vm or --machine hardware if Flatpak is needed")
    
    if not is_flatpak_installed():
        os.environ["DEBIAN_FRONTEND"] = "noninteractive"
        result = run("apt-get install -y -qq flatpak", check=False)
        if result.returncode != 0 or not is_flatpak_installed():
            print("  ⚠ Failed to install Flatpak")
            return False

    result = run(
        f"flatpak remote-add --system --if-not-exists {FLATPAK_REMOTE} "
        "https://flathub.org/repo/flathub.flatpakrepo",
        check=False,
    )
    if result.returncode != 0:
        print("  ⚠ Failed to configure the system Flathub remote")
        return False
    return True


def install_media_apps(config: SetupConfig) -> None:
    """Install only selected Debian asset editors, without recommended extras."""
    selected = [
        (label, package)
        for field, label, package in DEBIAN_MEDIA_APPS
        if getattr(config, field)
    ]
    if not selected:
        return
    labels = {package: label for label, package in selected}
    packages = [package for _label, package in selected]
    missing = missing_packages(packages)
    if not missing:
        for label, _package in selected:
            print(f"  ✓ {label} already installed")
        return
    os.environ["DEBIAN_FRONTEND"] = "noninteractive"
    print(f"  Installing {', '.join(labels[package] for package in missing)}...")
    result = run(
        ["apt-get", *APT_LOCK_OPTIONS, "install", "-y", "-qq", "--no-install-recommends", *missing],
        check=False,
    )
    remaining = missing_packages(missing)
    if result.returncode != 0 or remaining:
        failed = remaining[0] if remaining else missing[0]
        raise RuntimeError(f"{labels[failed]} installation failed")
    for package in missing:
        print(f"  ✓ {labels[package]} installed")


def install_remmina(config: SetupConfig) -> None:
    """Install and verify Remmina with its required RDP and VNC plugins."""
    packages = ("remmina", "remmina-plugin-rdp", "remmina-plugin-vnc")
    missing = missing_packages(packages)
    if not missing:
        print("  ✓ Remmina and plugins already installed")
        return
    os.environ["DEBIAN_FRONTEND"] = "noninteractive"
    result = run(
        ["apt-get", *APT_LOCK_OPTIONS, "install", "-y", "-qq", *missing],
        check=False,
    )
    if result.returncode != 0 or missing_packages(missing):
        raise RuntimeError("Remmina and required plugins installation failed")
    print("  ✓ Remmina installed/updated")


def install_office_apps(config: SetupConfig) -> None:
    """Install office suite (LibreOffice)."""
    if not config.install_office:
        return

    if config.use_flatpak:
        app_id = "org.libreoffice.LibreOffice"
        if is_flatpak_app_installed(app_id, system=True):
            if config.refresh_packages:
                update_system_flatpak(app_id, config=config)
            else:
                print("  ✓ LibreOffice already installed via Flatpak")
            return
        if not install_flatpak_if_needed():
            print("  Falling back to apt for LibreOffice installation")
        else:
            print("  Installing LibreOffice via Flatpak...")
            result = run(
                f"flatpak install --system -y {FLATPAK_REMOTE} {app_id}",
                check=False,
            )
            if result.returncode != 0 or not is_flatpak_app_installed(
                app_id, system=True
            ):
                raise RuntimeError("LibreOffice Flatpak installation failed")
            print("  ✓ LibreOffice installed via Flatpak")
            return
    
    if is_package_installed("libreoffice"):
        print("  ✓ LibreOffice already installed")
        return
    print("  Installing LibreOffice...")
    os.environ["DEBIAN_FRONTEND"] = "noninteractive"
    result = run("apt-get install -y -qq libreoffice", check=False)
    if result.returncode != 0 or not is_package_installed("libreoffice"):
        raise RuntimeError("LibreOffice installation failed")
    print("  ✓ LibreOffice installed")


def _microsoft_key_fingerprints(output: str) -> set[str]:
    """Extract normalized fingerprints from GnuPG colon output."""

    fingerprints: set[str] = set()
    for line in output.splitlines():
        fields = line.split(":")
        if fields[0] == "fpr" and len(fields) > 9 and fields[9]:
            fingerprints.add(fields[9].upper())
    return fingerprints


def _install_vscode() -> None:
    """Install VS Code from Microsoft's explicitly scoped signed APT source."""

    if is_package_installed("code") or os.path.exists("/usr/bin/code"):
        print("  ✓ Visual Studio Code already installed")
        return

    for path in (VSCODE_KEYRING, VSCODE_SOURCES):
        validate_filesystem_path(path)
        if os.path.islink(path):
            raise RuntimeError(
                f"refusing symlinked VS Code configuration path: {path}"
            )

    missing_deps = missing_packages(("ca-certificates", "wget", "gpg"))
    if missing_deps:
        os.environ["DEBIAN_FRONTEND"] = "noninteractive"
        dependencies = run(
            ["apt-get", *APT_LOCK_OPTIONS, "install", "-y", "-qq", *missing_deps],
            check=False,
        )
        if dependencies.returncode != 0:
            raise RuntimeError("Visual Studio Code repository dependencies failed")

    with tempfile.TemporaryDirectory(prefix="basaltwater-vscode-") as temporary_dir:
        key_path = os.path.join(temporary_dir, "microsoft.asc")
        dearmored_path = os.path.join(temporary_dir, "microsoft.gpg")
        download = run(
            f"wget --https-only -qO {shlex.quote(key_path)} "
            f"{shlex.quote(MICROSOFT_KEY_URL)}",
            check=False,
        )
        if download.returncode != 0:
            raise RuntimeError("could not download the Microsoft repository key")

        inspection = run(
            f"gpg --batch --with-colons --show-keys {shlex.quote(key_path)}",
            check=False,
            capture_output=True,
        )
        if (
            inspection.returncode != 0
            or MICROSOFT_KEY_FINGERPRINT
            not in _microsoft_key_fingerprints(inspection.stdout or "")
        ):
            raise RuntimeError("Microsoft repository key fingerprint did not match")

        dearmor = run(
            "gpg --batch --yes --dearmor "
            f"--output {shlex.quote(dearmored_path)} {shlex.quote(key_path)}",
            check=False,
        )
        if dearmor.returncode != 0:
            raise RuntimeError("could not prepare the Microsoft repository key")

        install_key = run(
            "install -o root -g root -m 0644 "
            f"{shlex.quote(dearmored_path)} {shlex.quote(VSCODE_KEYRING)}",
            check=False,
        )
        if install_key.returncode != 0:
            raise RuntimeError("could not install the Microsoft repository key")

    write_text_atomic(VSCODE_SOURCES, VSCODE_SOURCE_CONTENT, mode=0o644)
    update = run(
        [
            "apt-get",
            *APT_LOCK_OPTIONS,
            *APT_UPDATE_OPTIONS,
            "-o", f"Dir::Etc::sourcelist={VSCODE_SOURCES}",
            "-o", "Dir::Etc::sourceparts=-",
            "--no-list-cleanup",
            "update",
            "-qq",
        ],
        check=False,
    )
    if update.returncode != 0:
        raise RuntimeError("could not refresh the Visual Studio Code repository")

    install = run("apt-get install -y -qq code", check=False)
    if install.returncode != 0 or not (
        is_package_installed("code") or os.path.exists("/usr/bin/code")
    ):
        raise RuntimeError("Visual Studio Code installation failed")
    print("  ✓ Visual Studio Code installed")


def install_editor(config: SetupConfig) -> None:
    """Install the explicitly selected graphical editor."""

    if config.editor == "geany":
        if not install_package(
            "Geany",
            "geany",
            "apt-get install -y -qq geany",
        ):
            raise RuntimeError("Geany installation failed")
        return
    if config.editor == "vscode":
        _install_vscode()
        return
    raise RuntimeError("No supported graphical editor was selected")
