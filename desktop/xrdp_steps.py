"""Desktop and workstation setup steps."""

from __future__ import annotations

import glob
import grp
import ipaddress
import os
from pathlib import Path
import pwd
import re
import shlex
import time

from desktop.session_steps import STARTWM, assert_desktop_idle, install_session_runtime

from lib.config import SetupConfig
from lib.apt_sources import configure_xrdp_backports, get_debian_codename
from lib.atomic_io import remove_file_durable, write_text_atomic
from lib.machine_state import can_manage_system_services
from lib.maintenance_defaults import APT_LOCK_OPTIONS, APT_UPDATE_OPTIONS
from lib.remote_utils import (
    get_os_id,
    get_user_home,
    is_dry_run,
    is_package_installed,
    is_service_active,
    missing_packages,
    run,
)
from lib.xrdp_certificate import (
    DEFAULT_XRDP_CERTIFICATE,
    DEFAULT_XRDP_PRIVATE_KEY,
    inspect_xrdp_certificate_pair,
)

_XRDP_XORG_LAUNCHER = "/usr/local/libexec/basaltwater-xrdp-Xorg"
_XRDP_CONFIG = "/etc/xrdp/xrdp.ini"
_XRDP_SESMAN_CONFIG = "/etc/xrdp/sesman.ini"
_XRDP_CONFIG_MARKER = "; Managed by Basaltwater"
_XRDP_FRONTEND_DROPIN = Path("/etc/systemd/system/xrdp.service.d/90-basaltwater-frontend.conf")
_XRDP_FRONTEND_DROPIN_MARKER = "# Managed by Basaltwater\n"
_XRDP_APPARMOR_LOCAL = "/etc/apparmor.d/local/Xorg"
_XRDP_BACKPORTS_SOURCES = "/etc/apt/sources.list.d/basaltwater-xrdp.sources"
# Upstream completes the December 2026 advisory fixes in 0.10.8.
_XRDP_ADVISORY_FIX_VERSION = "0.10.8"
_XRDP_BACKPORTS_MINIMUM = (("xrdp", _XRDP_ADVISORY_FIX_VERSION), ("xorgxrdp", "1:0.10.5"))
_XRDP_FORBIDDEN_UPGRADES = (
    "libc6",
    "systemd",
    "xserver-xorg-core",
    "linux-image",
    "linux-headers",
)
_XRDP_DPKG_OPTIONS = (
    "-o Dpkg::Options::=--force-confdef "
    "-o Dpkg::Options::=--force-confold"
)
# Keep this aligned with xorgxrdp's built-in glamor allowlist. In particular,
# virtio_gpu is not included: a Proxmox VirtIO recovery display is not enough
# evidence that the guest has a stable VirGL render path for xrdpdev.
_XRDP_GLAMOR_DRIVERS = frozenset({"amdgpu", "i915", "xe", "msm", "radeon"})
_XRDP_GLAMOR_DRIVER_LIST = "amdgpu i915 xe msm radeon"


def _install_xrdp_packages(
    packages: tuple[str, ...], *, minimum_versions: tuple[tuple[str, str], ...] = (),
) -> None:
    """Install XRDP packages without optional dependency stacks."""
    from lib.validation import validate_package_name

    for package in packages:
        validate_package_name(package)
    package_list = shlex.join(packages)
    apt_prefix = f"apt-get {shlex.join(APT_LOCK_OPTIONS)} -o APT::Get::allow-downgrades=false install"
    simulation = run(
        f"{apt_prefix} --simulate {_XRDP_DPKG_OPTIONS}"
        f" --no-install-recommends --no-remove {package_list}",
        check=False,
        capture_output=True,
    )
    if simulation.returncode != 0:
        raise RuntimeError(
            "xRDP package installation failed; could not simulate the transaction"
        )
    simulated_installs = {}
    for line in (simulation.stdout or "").splitlines():
        match = re.match(r"Inst (\S+)(?: \[[^\]]+\])? \((\S+)", line)
        if match:
            name, version = match.groups()
            simulated_installs[name.split(":", 1)[0]] = version
    forbidden = sorted(
        package
        for package in simulated_installs
        if any(
            package == forbidden_name
            or package.startswith(f"{forbidden_name}-")
            for forbidden_name in _XRDP_FORBIDDEN_UPGRADES
        )
    )
    if forbidden:
        raise RuntimeError(
            "refusing xRDP installation because it would upgrade core packages: "
            + ", ".join(forbidden)
        )
    for package, minimum in minimum_versions:
        version = simulated_installs.get(package)
        if version is None:
            unsuitable = _xrdp_package_needs_upgrade(package, minimum)
        else:
            unsuitable = run(["dpkg", "--compare-versions", version, "ge", minimum], check=False).returncode != 0
        if unsuitable:
            raise RuntimeError(f"{package} requires version {minimum} or newer from Debian 13 backports; check APT policy")

    install_result = run(
        f"{apt_prefix} -y -qq {_XRDP_DPKG_OPTIONS}"
        f" --no-install-recommends --no-remove {package_list}",
        check=False,
    )
    if install_result.returncode != 0:
        raise RuntimeError(
            "xRDP package installation failed; check APT sources and package-manager output"
        )

def _generate_sesman_ini(config: SetupConfig) -> str:
    """Generate complete sesman.ini content.
    
    Uses Xorg+xorgxrdp backend exclusively for the most stable resize behaviour.
    Xvnc is NOT included because it doesn't emit RANDR events, causing desktop
    freezes when the RDP window is resized.

    This path is tuned for VM-first desktops with persistent user services.
    """
    
    # Only Xorg backend - Xvnc disabled due to resize issues
    # Xorg+xorgxrdp: proper RANDR events, dynamic resize works correctly
    # Xvnc: doesn't emit RRScreenChangeNotify -> desktop freezes on resize
    return f'''[Globals]
EnableUserWindowManager=false
DefaultWindowManager={STARTWM}
ReconnectScript=/bin/true

[Security]
AllowRootLogin=false
MaxLoginRetry=3
TerminalServerUsers=basaltwater-desktop
AlwaysGroupCheck=true
AllowAlternateShell=false
SessionSockdirGroup=xrdp

[Sessions]
X11DisplayOffset=10
MaxSessions=1
KillDisconnected=false
DisconnectedTimeLimit=0
IdleTimeLimit={config.rdp_idle_timeout}
Policy=UB

[Logging]
LogFile=/var/log/xrdp-sesman.log
LogLevel=INFO
EnableSyslog=true
SyslogLevel=INFO

[Xorg]
param={_XRDP_XORG_LAUNCHER}
param=-config
# Xorg rejects absolute -config paths when sesman starts it as a non-root user.
# This trusted-search-path form resolves to /etc/X11/xrdp/xorg.conf on Debian.
param=xrdp/xorg.conf
param=-noreset
param=-nolisten
param=tcp
param=-logfile
# Debian's enforced Xorg AppArmor profile permits per-user Xorg logs here.
param=.local/share/xorg/Xorg.%s.log
'''


def _find_xrdp_glamor_render_node() -> tuple[str, str] | None:
    """Find a render node using a driver supported by xorgxrdp glamor."""
    for render_node in sorted(glob.glob("/dev/dri/renderD[0-9]*")):
        node_name = os.path.basename(render_node)
        if not node_name.startswith("renderD") or not node_name[7:].isdigit():
            continue
        driver_link = os.path.join(
            "/sys/class/drm", node_name, "device", "driver"
        )
        driver = os.path.basename(os.path.realpath(driver_link))
        if driver in _XRDP_GLAMOR_DRIVERS:
            return render_node, driver
    return None


def _detect_xrdp_glamor_render_node(username: str) -> tuple[str, str] | None:
    """Enable glamor only when the desktop user can access a supported GPU."""
    render_info = _find_xrdp_glamor_render_node()
    if render_info is None:
        return None

    render_node, _driver = render_info
    _ensure_user_in_group(username, "render")
    quoted_username = shlex.quote(username)
    quoted_render_node = shlex.quote(render_node)
    access_check = run(
        f"runuser -u {quoted_username} -- test -r {quoted_render_node}"
        f" -a -w {quoted_render_node}",
        check=False,
    )
    if access_check.returncode != 0:
        print(
            f"  ⚠ Supported GPU found at {render_node}, but {username} "
            "cannot access its render node; using software rendering"
        )
        return None
    return render_info


def _generate_xorg_conf(render_node: str | None = None) -> str:
    """Generate managed xorgxrdp configuration with optional glamor."""
    if render_node is None:
        acceleration_options = (
            '    # No supported, accessible DRM render node was detected.\n'
            '    # An empty device disables the driver default render-node probe.\n'
            '    Option "DRMDevice" ""\n'
        )
    else:
        acceleration_options = (
            '    # Enable glamor only for a supported, accessible render node.\n'
            f'    Option "DRMDevice" "{render_node}"\n'
            '    Option "DRI3" "1"\n'
            f'    Option "DRMAllowList" "{_XRDP_GLAMOR_DRIVER_LIST}"\n'
        )
    return '''Section "ServerLayout"
    Identifier "X11 Server"
    Screen "Screen (xrdpdev)"
    InputDevice "xrdpMouse" "CorePointer"
    InputDevice "xrdpKeyboard" "CoreKeyboard"
EndSection

Section "ServerFlags"
    Option "DefaultServerLayout" "X11 Server"
    Option "DontVTSwitch" "on"
    Option "AutoAddDevices" "off"
    Option "AutoAddGPU" "off"
    # Disable screen saver and DPMS to prevent display management conflicts
    Option "StandbyTime" "0"
    Option "SuspendTime" "0"
    Option "OffTime" "0"
    Option "BlankTime" "0"
EndSection

Section "Module"
    Load "fb"
    Load "glamoregl"
    Load "xorgxrdp"
EndSection

Section "InputDevice"
    Identifier "xrdpKeyboard"
    Driver "xrdpkeyb"
EndSection

Section "InputDevice"
    Identifier "xrdpMouse"
    Driver "xrdpmouse"
EndSection

Section "Monitor"
    Identifier "Monitor"
    HorizSync 30-80
    VertRefresh 50-75
EndSection

Section "Device"
    Identifier "Video Card (xrdpdev)"
    Driver "xrdpdev"
{acceleration_options}EndSection

Section "Screen"
    Identifier "Screen (xrdpdev)"
    Device "Video Card (xrdpdev)"
    Monitor "Monitor"
    DefaultDepth 24
    SubSection "Display"
        Depth 24
        # xrdpdev requires a usable mode before it can create the screen.
        Modes "640x480" "800x600" "1024x768" "1280x720" "1280x1024" "1600x900" "1920x1080"
        # Virtual screen size to support dynamic resizing (up to 4K: 3840x2160)
        # Supports 4K and common ultrawide resolutions
        Virtual 3840 2160
    EndSubSection
EndSection
'''.format(acceleration_options=acceleration_options)


def _xrdp_bind_address(config: SetupConfig) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    from lib.validation import validate_network_ip

    return ipaddress.ip_address(validate_network_ip(
        config.rdp_bind_address if config.enable_rdp else "127.0.0.1",
        "RDP bind address",
    ))


def _generate_xrdp_ini(config: SetupConfig, template: str) -> str:
    """Render validated XRDP listener and channel policy into its template."""
    address = _xrdp_bind_address(config)
    listener = f"tcp6://{{{address}}}:3389" if address.version == 6 else f"tcp://{address}:3389"
    replacements = {
        "{RDP_LISTENER}": listener,
        "{RDP_CLIPBOARD}": str(config.rdp_clipboard).lower(),
        "{RDP_DRIVE_REDIRECTION}": str(config.rdp_drive_redirection).lower(),
        "{RDP_AUDIO}": str(config.rdp_audio).lower(),
    }
    rendered = template
    for placeholder, value in replacements.items():
        rendered = rendered.replace(placeholder, value)
    return rendered


def _ensure_user_in_group(username: str, group: str) -> bool:
    """Ensure the given user is a member of the given group."""
    quoted_username = shlex.quote(username)
    quoted_group = shlex.quote(group)
    membership_check_cmd = f"id -nG {quoted_username} | tr ' ' '\\n' | grep -Fxq {quoted_group}"
    membership_check = run(membership_check_cmd, check=False)
    if membership_check.returncode == 0:
        return False

    add_result = run(
        f"getent group {quoted_group} && adduser {quoted_username} {quoted_group}",
        check=False,
    )
    if add_result.returncode != 0:
        print(f"  ⚠ Could not add {username} to group {group}")
        return False

    membership_check = run(membership_check_cmd, check=False)
    if membership_check.returncode != 0:
        print(f"  ⚠ Could not verify membership after adding {username} to group {group}")
        return False

    return True


def _refresh_services(*services: str, reload_running_services: bool = True) -> None:
    """Refresh active services and start inactive ones."""
    active_services = [service for service in services if is_service_active(service)]
    inactive_services = [service for service in services if service not in active_services]

    if reload_running_services and active_services:
        active_list = " ".join(shlex.quote(service) for service in active_services)
        run(f"systemctl reload-or-restart {active_list}")

    if inactive_services:
        inactive_list = " ".join(shlex.quote(service) for service in inactive_services)
        run(f"systemctl start {inactive_list}")


def _remove_legacy_xrdp_socket_environment() -> None:
    """Remove the obsolete static socket-path overrides from older setups."""
    removed = False
    for service in ("xrdp", "xrdp-sesman"):
        dropin_path = f"/etc/systemd/system/{service}.service.d/basaltwater.conf"
        if os.path.exists(dropin_path):
            try:
                os.remove(dropin_path)
            except FileNotFoundError:
                continue
            removed = True
    if removed:
        run("systemctl daemon-reload")


def _configure_xrdp_apparmor_socket_access(render_node: str | None = None) -> None:
    """Permit confined Xorg to use xorgxrdp transport and capture buffers."""
    render_rule = ""
    if render_node is not None:
        render_rule = (
            "# xorgxrdp glamor render node selected during setup\n"
            f"{render_node} rw,\n"
        )
    os.makedirs(os.path.dirname(_XRDP_APPARMOR_LOCAL), exist_ok=True)
    with open(_XRDP_APPARMOR_LOCAL, "w", encoding="utf-8") as rules:
        rules.write(
            "# basaltwater: xorgxrdp per-user transport sockets\n"
            "owner /run/xrdp/sockdir/** rw,\n"
            "# xorgxrdp uses POSIX shared memory for RDP frame capture\n"
            "owner /dev/shm/ rw,\n"
            "owner /dev/shm/** rw,\n"
            + render_rule
            + "unix (create, bind, listen, accept, receive, send) type=stream,\n"
        )
    run("apparmor_parser -r /etc/apparmor.d/Xorg", check=False)


def _validate_xrdp_tls_certificate() -> None:
    """Refuse to activate XRDP with an unusable TLS certificate/key pair."""
    health = inspect_xrdp_certificate_pair(
        DEFAULT_XRDP_CERTIFICATE,
        DEFAULT_XRDP_PRIVATE_KEY,
    )
    for detail in health.details:
        prefix = "⚠" if health.status == "warning" else "✗"
        print(f"  {prefix} {detail}")
    if health.status == "error":
        run("systemctl stop xrdp", check=False)
        raise RuntimeError("XRDP TLS certificate validation failed")
    print("  ✓ XRDP TLS certificate and private key validated")


def _xrdp_package_needs_upgrade(package: str, minimum: str) -> bool:
    """Check the installed version using Debian's package version ordering."""
    version = run(["dpkg-query", "-W", "-f=${Version}", package], check=False, capture_output=True)
    value = (getattr(version, "stdout", None) or "").strip()
    if version.returncode != 0 or not value:
        return True
    return run(["dpkg", "--compare-versions", value, "ge", minimum], check=False).returncode != 0


def _service_is_enabled(service: str) -> bool:
    result = run(f"systemctl is-enabled {shlex.quote(service)}", check=False, capture_output=True)
    return result.returncode == 0 and (getattr(result, "stdout", None) or "").strip() == "enabled"


def _require_peer_authenticated_sesrun() -> str:
    """Older XRDP releases cannot perform the passwordless local start flow."""
    version = run(["dpkg-query", "-W", "-f=${Version}", "xrdp"], capture_output=True)
    value = version.stdout.strip()
    if not value or run(["dpkg", "--compare-versions", value, "ge", "0.10.0"], check=False).returncode:
        raise RuntimeError("Shared desktops require XRDP 0.10 or newer; rerun setup with --refresh-packages")
    run(["test", "-x", "/usr/bin/xrdp-sesrun"])
    return value


def _warn_unrestricted_xrdp(config: SetupConfig, version: str) -> None:
    """Flag direct ingress while the installed upstream version predates the fixes."""
    if not config.enable_rdp or _xrdp_bind_address(config).is_loopback:
        return
    sources = config.effective_rdp_sources()
    if sources and all(source not in {"0.0.0.0/0", "::/0"} for source in sources):
        return
    comparison = run(["dpkg", "--compare-versions", version, "lt", _XRDP_ADVISORY_FIX_VERSION], check=False)
    if comparison.returncode == 0:
        print(
            f"  ⚠ Direct RDP has no source restriction. Installed XRDP {version} predates the upstream "
            f"{_XRDP_ADVISORY_FIX_VERSION} security fixes. Check Debian's patch status and restrict "
            "RDP to trusted networks with --rdp-source or --access-source."
        )


def _configure_xrdp_frontend_identity(version: str) -> None:
    """Run the frontend without a privileged listener process."""
    # Since 0.10.7, a root-started frontend in fork mode keeps its startup
    # identity in the listener and only drops privileges in connection workers.
    comparison = run(["dpkg", "--compare-versions", version, "ge", "0.10.5"], check=False)
    if comparison.returncode not in (0, 1):
        raise RuntimeError("Could not compare the installed XRDP package version")
    dropin = _XRDP_FRONTEND_DROPIN
    if dropin.is_symlink() or (dropin.exists() and (
        not dropin.is_file() or not dropin.read_text(encoding="utf-8").startswith(_XRDP_FRONTEND_DROPIN_MARKER)
    )):
        raise RuntimeError(f"Custom xrdp unit drop-in requires administrator migration: {dropin}")
    if comparison.returncode == 1:
        # Starting directly as a service account is supported from 0.10.5.
        if remove_file_durable(str(dropin)):
            run(["systemctl", "daemon-reload"])
        return

    write_text_atomic(str(dropin), _XRDP_FRONTEND_DROPIN_MARKER + "[Service]\nUser=xrdp\nGroup=xrdp\n", mode=0o644)
    run(["systemctl", "daemon-reload"])
    effective = run(["systemctl", "show", "--property=User,Group", "xrdp.service"], capture_output=True)
    if not {"User=xrdp", "Group=xrdp"}.issubset(effective.stdout.splitlines()):
        raise RuntimeError(
            "xrdp.service is not configured to start as xrdp:xrdp. "
            "Inspect conflicting overrides with systemctl cat xrdp.service."
        )


def _verify_xrdp_listener(config: SetupConfig) -> None:
    """Check xRDP's bound endpoints and effective identity after activation."""
    address = _xrdp_bind_address(config)
    endpoint = f"[{address}]:3389" if address.version == 6 else f"{address}:3389"
    # A Type=exec systemd service can report successful startup before bind.
    expected_uid = pwd.getpwnam("xrdp").pw_uid
    expected_gid = grp.getgrnam("xrdp").gr_gid
    deadline = time.monotonic() + 5
    while True:
        process = run(
            ["systemctl", "show", "--property=ActiveState,Result,MainPID", "xrdp.service"],
            capture_output=True,
        )
        properties = dict(line.split("=", 1) for line in process.stdout.splitlines() if "=" in line)
        pid = properties.get("MainPID", "")
        reason = (f"xrdp.service has no main process (state={properties.get('ActiveState', 'unknown')}, "
                  f"result={properties.get('Result', 'unknown')})")
        if pid.isdecimal() and int(pid) > 0:
            bound = set()
            for family in (4, 6):
                listeners = run(["ss", f"-{family}", "-Hltnp"], capture_output=True)
                wildcard = "0.0.0.0" if family == 4 else "[::]"
                for line in listeners.stdout.splitlines():
                    fields = line.split()
                    if len(fields) >= 5 and re.search(rf"\bpid={pid},", line):
                        bound.add(fields[3].replace("*:", f"{wildcard}:", 1))
            status = run(["cat", f"/proc/{pid}/status"], check=False, capture_output=True)
            identities = {line.partition(":")[0]: line.partition(":")[2].split() for line in status.stdout.splitlines()}
            if not bound:
                reason = "no TCP listener could be attributed to the xRDP main process"
            elif bound != {endpoint}:
                reason = "the xRDP main process has a different or additional TCP listener"
            elif not identities.get("Uid") or not identities.get("Gid"):
                reason = "the xRDP main process credentials could not be read"
            elif (
                expected_uid == 0 or identities["Uid"] != [str(expected_uid)] * 4
                or expected_gid == 0 or identities["Gid"] != [str(expected_gid)] * 4
            ):
                reason = (
                    "the xRDP main process did not assume the configured non-root user and group "
                    f"(expected UID {expected_uid} and GID {expected_gid}; "
                    f"found UIDs {' '.join(identities['Uid'])} and GIDs {' '.join(identities['Gid'])})"
                )
            else:
                return
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"Could not verify unprivileged xRDP listener on {endpoint}: {reason}. "
                "Inspect the startup logs with journalctl -u xrdp -u xrdp-sesman."
            )
        time.sleep(0.2)


def stop_unneeded_xrdp(config: SetupConfig) -> None:
    """Retire a previously managed frontend on a return to headless setup."""
    if config.include_desktop or config.enable_rdp or not can_manage_system_services(config.machine_type):
        return
    if is_dry_run():
        print("  [DRY-RUN] Would stop a previously managed xRDP frontend")
        return
    if not is_package_installed("xrdp"):
        return
    for path, marker in (
        (_XRDP_CONFIG, _XRDP_CONFIG_MARKER),
        (_XRDP_SESMAN_CONFIG, f"param={_XRDP_XORG_LAUNCHER}"),
    ):
        try:
            with open(path, encoding="utf-8") as configuration:
                if marker in configuration.read().splitlines():
                    run("systemctl disable --now xrdp")
                    print("  ✓ Managed xRDP frontend stopped and disabled")
                    return
        except FileNotFoundError:
            continue


def install_xrdp(config: SetupConfig) -> None:
    if is_dry_run():
        print("  [DRY-RUN] Would install and configure xRDP")
        return

    assert_desktop_idle(config)

    safe_username = shlex.quote(config.username)
    user_home = get_user_home(config.username)
    xorg_log_dir = os.path.join(user_home, ".local", "share", "xorg")
    sesman_config = _XRDP_SESMAN_CONFIG
    xrdp_config = _XRDP_CONFIG
    
    os.environ["DEBIAN_FRONTEND"] = "noninteractive"
    debian = get_os_id() == "debian"
    use_backports = debian and get_debian_codename() == "trixie"
    source_changed = use_backports and configure_xrdp_backports()
    # Minimal desktop installs omit the recommended X server. Install it from
    # normal distro candidates before the XRDP transaction; its core-package
    # guard must still reject any Xserver changes introduced by that transaction.
    if not is_package_installed("xserver-xorg-core"):
        prerequisite = run(
            f"apt-get install -y -qq {_XRDP_DPKG_OPTIONS}"
            " --no-install-recommends --no-remove --no-upgrade xserver-xorg-core",
            check=False,
        )
        if prerequisite.returncode != 0 or not is_package_installed("xserver-xorg-core"):
            raise RuntimeError(
                "xRDP package installation failed; could not install the required Xorg server"
            )
    required_packages = (
        "xrdp",
        "xorgxrdp",
        "dbus-x11",
        "x11-xserver-utils",
        "x11-utils",
        "xdotool",
        "scrot",
    )
    if config.rdp_clipboard or config.rdp_drive_redirection:
        # XRDP depends on the FUSE library, but its file mount also needs fusermount3.
        required_packages += ("fuse3",)
    missing = missing_packages(required_packages)
    minimum = _XRDP_BACKPORTS_MINIMUM if use_backports else (("xrdp", "0.10.0"),)
    if config.refresh_packages:
        packages_to_install = required_packages
    else:
        packages_to_install = tuple(missing)
        if debian and (source_changed or any(
            package in missing or _xrdp_package_needs_upgrade(package, version)
            for package, version in minimum
        )):
            packages_to_install = tuple(dict.fromkeys(("xrdp", "xorgxrdp", *missing)))
    if packages_to_install:
        if use_backports:
            update_command = ["apt-get", "update", "-qq", *APT_LOCK_OPTIONS, *APT_UPDATE_OPTIONS]
            if os.path.isfile(_XRDP_BACKPORTS_SOURCES):
                update_command.extend([
                    "-o", f"Dir::Etc::sourcelist={_XRDP_BACKPORTS_SOURCES}",
                    "-o", "Dir::Etc::sourceparts=-",
                    "--no-list-cleanup",
                ])
            update = run(update_command, check=False)
            if update.returncode:
                raise RuntimeError("could not refresh Debian Trixie backports metadata")
            _install_xrdp_packages(packages_to_install, minimum_versions=_XRDP_BACKPORTS_MINIMUM)
        else:
            _install_xrdp_packages(packages_to_install)
    else:
        print("  ✓ xRDP packages already installed")

    remaining = missing_packages(required_packages)
    if remaining:
        raise RuntimeError(
            "xRDP package installation was incomplete: "
            + ", ".join(remaining)
        )
    if use_backports and any(_xrdp_package_needs_upgrade(package, version) for package, version in minimum):
        raise RuntimeError("XRDP and xorgxrdp must meet the Debian 13 backports baseline; check APT policy")
    print("  ✓ xRDP packages installed (Xorg+xorgxrdp backend for dynamic resolution)")
    xrdp_version = _require_peer_authenticated_sesrun()
    _warn_unrestricted_xrdp(config, xrdp_version)

    # Debian's Xorg AppArmor profile denies XRDP's traditional
    # ~/.xorgxrdp.<display>.log path. Create the profile-approved log directory
    # as the desktop user so rootless Xorg can start and write its diagnostics.
    log_dir_result = run(
        f"runuser -u {safe_username} -- mkdir -p {shlex.quote(xorg_log_dir)}",
        check=False,
    )
    if log_dir_result.returncode != 0:
        raise RuntimeError("could not create the per-user Xorg log directory")
    run(f"runuser -u {safe_username} -- chmod 700 {shlex.quote(xorg_log_dir)}")
    _remove_legacy_xrdp_socket_environment()
    launcher_dir = os.path.dirname(_XRDP_XORG_LAUNCHER)
    os.makedirs(launcher_dir, exist_ok=True)
    with open(_XRDP_XORG_LAUNCHER, "w", encoding="utf-8") as launcher:
        launcher.write(
            "#!/bin/sh\n"
            'export XRDP_SOCKET_PATH="/run/xrdp/sockdir/$(id -u)"\n'
            'exec /usr/lib/xorg/Xorg "$@"\n'
        )
    run(f"chmod 755 {shlex.quote(_XRDP_XORG_LAUNCHER)}")
    render_info = _detect_xrdp_glamor_render_node(config.username)
    render_node = render_info[0] if render_info is not None else None
    _configure_xrdp_apparmor_socket_access(render_node)
    if render_info is None:
        print("  ✓ xRDP software rendering selected (no supported accessible GPU)")
    else:
        print(
            f"  ✓ xRDP glamor acceleration enabled ({render_info[1]}, {render_node})"
        )
    # Configure Xwrapper to allow XRDP sessions to start X server
    # This is critical for preventing session freezes and startup issues
    xwrapper_config = "/etc/X11/Xwrapper.config"
    xwrapper_content = """# Xwrapper configuration for XRDP
# Allow any user to start X server (required for remote desktop sessions)
allowed_users=anybody
# Don't require root privileges
needs_root_rights=no
"""
    
    os.makedirs(os.path.dirname(xwrapper_config), exist_ok=True)
    if os.path.exists(xwrapper_config) and not os.path.exists(f"{xwrapper_config}.bak"):
        run(f"cp {xwrapper_config} {xwrapper_config}.bak")
    with open(xwrapper_config, "w") as f:
        f.write(xwrapper_content)

    # Ensure xrdp can create its runtime dirs/sockets
    if not _service_is_enabled("xrdp-sesman"):
        run("systemctl enable xrdp-sesman", check=False)
    
    _ensure_user_in_group("xrdp", "ssl-cert")
    _validate_xrdp_tls_certificate()
    
    # Generate sesman.ini with Xorg backend only
    if os.path.exists(sesman_config) and not os.path.exists(f"{sesman_config}.bak"):
        run(f"cp {sesman_config} {sesman_config}.bak")
    
    with open(sesman_config, "w") as f:
        f.write(_generate_sesman_ini(config))
    print("  ✓ Session manager configuration deployed")

    if os.path.exists(xrdp_config) and not os.path.exists(f"{xrdp_config}.bak"):
        run(f"cp {xrdp_config} {xrdp_config}.bak")
    template_path = os.path.join(os.path.dirname(__file__), "config", "xrdp.ini.template")
    with open(template_path, encoding="utf-8") as f:
        xrdp_content = _generate_xrdp_ini(config, f.read())
    with open(xrdp_config, "w") as f:
        f.write(xrdp_content)
    print("  ✓ xRDP configuration deployed")

    # Configure xorgxrdp - required for all XRDP environments
    # Fix for Debian Trixie/X.Org 21.1.16: glamoregl must be loaded before xorgxrdp
    # to resolve undefined glamor_xv_init symbol errors.
    # Glamor is enabled only when setup found a supported, accessible render
    # node; otherwise the software-rendered path remains the safe fallback.
    # Large virtual screen supports up to 4K+ resolutions for dynamic resizing.
    xorg_conf_path = "/etc/X11/xrdp/xorg.conf"
    xorg_conf_dir = os.path.dirname(xorg_conf_path)
    os.makedirs(xorg_conf_dir, exist_ok=True)
    if os.path.exists(xorg_conf_path) and not os.path.exists(f"{xorg_conf_path}.bak"):
        run(f"cp {xorg_conf_path} {xorg_conf_path}.bak")
    with open(xorg_conf_path, "w") as f:
        f.write(_generate_xorg_conf(render_node))
    print("  ✓ xorgxrdp configuration deployed")
    
    install_session_runtime(config)
    try:
        _configure_xrdp_frontend_identity(xrdp_version)
        # A config reload can leave the old sesman binary running after apt upgrades it.
        run("systemctl restart xrdp-sesman")
        # The frontend reads its bind and runtime identity at process startup.
        run("systemctl restart xrdp")
        _verify_xrdp_listener(config)
    except Exception:
        run("systemctl disable --now xrdp", check=False)
        raise
    if not _service_is_enabled("xrdp"):
        run("systemctl enable xrdp")

    print("  ✓ xRDP configured")


def harden_xrdp(config: SetupConfig) -> None:
    """Harden xRDP with TLS encryption and group restrictions.
    
    Note: Security settings are already configured in xrdp.ini and sesman.ini templates.
    This function ensures the xrdp user has proper permissions and only refreshes
    services when that access changes or the services are not running.
    """
    if is_dry_run():
        print("  [DRY-RUN] Would verify shared desktop TLS and owner access")
        return
    xrdp_config = "/etc/xrdp/xrdp.ini"
    
    if not os.path.exists(xrdp_config):
        print("  ⚠ xRDP not installed, skipping hardening")
        return
    
    # Ensure xrdp user has access to SSL certificates
    ssl_cert_changed = _ensure_user_in_group("xrdp", "ssl-cert")
    _refresh_services("xrdp", reload_running_services=ssl_cert_changed)
    
    print("  ✓ xRDP hardened (TLS encryption, strong ciphers, group restrictions)")
