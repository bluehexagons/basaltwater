"""Desktop environment setup steps."""

from __future__ import annotations
import glob
import os
import pwd
import shlex

from desktop.home_setup import apply_home_settings
from desktop.xfce_config import LEGACY_DISPLAYS, LEGACY_XFSETTINGSD, remove_legacy_pm_stub

from lib.config import SetupConfig
from lib.maintenance_defaults import APT_LOCK_OPTIONS
from lib.validation import validate_filesystem_path
from lib.remote_utils import (
    install_package,
    is_dry_run,
    is_package_installed,
    missing_packages,
    run,
)

_XFCE_CHANNELS = ".config/xfce4/xfconf/xfce-perchannel-xml"


def install_desktop(config: SetupConfig) -> None:
    """Install a desktop environment (XFCE, i3, Cinnamon, or LXQt)."""
    if is_dry_run():
        print(f"  [DRY-RUN] Would install the {config.desktop.upper()} desktop")
        return

    if config.desktop == "xfce":
        package = "xfce4"
        install_cmd = "apt-get install -y -qq --no-install-recommends xfce4 xfce4-goodies"
    elif config.desktop == "i3":
        package = "i3"
        install_cmd = "apt-get install -y -qq --no-install-recommends i3 i3status i3lock dmenu"
    elif config.desktop == "cinnamon":
        package = "cinnamon"
        install_cmd = "apt-get install -y -qq --no-install-recommends cinnamon cinnamon-core"
    elif config.desktop == "lxqt":
        package = "lxqt-core"
        install_cmd = "apt-get install -y -qq --no-install-recommends lxqt-core lxqt-config lxqt-session"
    else:
        raise ValueError(f"Unsupported shared desktop environment: {config.desktop}")
    
    if is_package_installed(package):
        print(f"  ✓ {config.desktop.upper()} desktop already installed")
        return
    
    if not install_package(f"{config.desktop.upper()} desktop", package, install_cmd):
        raise RuntimeError(
            f"{config.desktop.upper()} desktop installation failed; "
            "check APT sources and package-manager output"
        )


def _reload_notification_service(username: str) -> None:
    """Apply the notification condition to a running user manager."""
    runtime = f"/run/user/{pwd.getpwnam(username).pw_uid}"
    if not os.path.exists(f"{runtime}/bus"):
        return  # The next login reads the new definition.
    # A pattern succeeds when the service was never loaded.
    for arguments in (["daemon-reload"], ["reset-failed", "xfce4-notifyd*"]):
        result = run(
            ["runuser", "-u", username, "--", "env", f"XDG_RUNTIME_DIR={runtime}",
             f"DBUS_SESSION_BUS_ADDRESS=unix:path={runtime}/bus", "systemctl", "--user", *arguments],
            check=False, capture_output=True, timeout=30,
        )
        if result.returncode != 0:
            print("  ⚠ Could not refresh the notification service; the change applies after the next reboot")
            return


def configure_xfce_for_rdp(config: SetupConfig) -> None:
    """Configure XFCE to work properly in RDP sessions.
    
    Fixes common issues:
    - Disables light-locker (crashes without display manager)
    - Starts notifications in the desktop session instead of the user manager
    - Disables xfce4-power-manager display features (no DPMS in RDP)
    - Retires the legacy global power-management stub
    - Removes problematic autostart entries
    - Removes stale XFCE display profiles that conflict with xorgxrdp RANDR
    - Sets XRDP-specific environment indicators
    """
    if config.desktop != "xfce":
        return

    if is_dry_run():
        print("  [DRY-RUN] Would configure XFCE for RDP compatibility")
        return
    
    edits = []
    # The shared desktop has a private bus/display; the global user manager
    # deliberately has neither. Start notifications directly in this session,
    # and skip the packaged user service there. Headless browsers ask that bus
    # for notifications, which otherwise leaves the service failed.
    notify_paths = sorted(glob.glob("/usr/lib/*/xfce4/notifyd/xfce4-notifyd")
                          + glob.glob("/usr/lib/xfce4/notifyd/xfce4-notifyd"))
    if notify_paths:
        notifyd = notify_paths[0]
        validate_filesystem_path(notifyd)
        edits.append(("write", ".config/autostart/xfce4-notifyd.desktop",
                      "[Desktop Entry]\nType=Application\nName=XFCE Notifications\n"
                      f"Exec={notifyd}\nOnlyShowIn=XFCE;\nTerminal=false\n"))
        edits.append(("write", ".config/systemd/user/xfce4-notifyd.service.d/basaltwater.conf",
                      "# Managed by basaltwater desktop setup\n[Unit]\nConditionEnvironment=DISPLAY\n"))
    
    # 1. Disable light-locker (crashes in RDP sessions without display manager)
    edits.append(("write", ".config/autostart/light-locker.desktop", """[Desktop Entry]
Type=Application
Name=Light Locker
Comment=Screen Locker (disabled for RDP)
Hidden=true
"""))
    
    # 2. Remove older basaltwater workaround that disabled xfsettingsd entirely.
    # xfsettingsd is needed for normal XFCE settings; stale display profiles are
    # the part that conflicts with xorgxrdp's RANDR-driven resize events.
    edits.append(("retire", ".config/autostart/xfsettingsd.desktop", LEGACY_XFSETTINGSD))
    
    # Retire the global warning-suppression shim without touching user tools.
    remove_legacy_pm_stub()
    
    # 5. Configure xfce4-power-manager to not manage displays
    power_manager_xml = """<?xml version="1.0" encoding="UTF-8"?>
<channel name="xfce4-power-manager" version="1.0">
  <property name="xfce4-power-manager" type="empty">
    <property name="dpms-enabled" type="bool" value="false"/>
    <property name="dpms-on-ac-sleep" type="uint" value="0"/>
    <property name="dpms-on-ac-off" type="uint" value="0"/>
    <property name="dpms-on-battery-sleep" type="uint" value="0"/>
    <property name="dpms-on-battery-off" type="uint" value="0"/>
    <property name="brightness-switch-restore-on-exit" type="int" value="-1"/>
    <property name="brightness-switch" type="int" value="0"/>
    <property name="handle-brightness-keys" type="bool" value="false"/>
  </property>
</channel>
"""
    edits.extend([
        ("merge-xfce", f"{_XFCE_CHANNELS}/xfce4-power-manager.xml", power_manager_xml),
        ("retire", f"{_XFCE_CHANNELS}/displays.xml", LEGACY_DISPLAYS),
        ("clean-xfwm", f"{_XFCE_CHANNELS}/xfwm4.xml", ""),
    ])
    apply_home_settings(config.username, edits)
    if notify_paths:
        _reload_notification_service(config.username)
    
    print("  ✓ XFCE configured for RDP compatibility")
    print("    - light-locker disabled (prevents crashes)")
    print("    - Known legacy display overrides retired; custom profiles preserved")
    print("    - Display power management disabled (no DPMS in RDP)")
    print("    - Unrelated window-manager and power preferences preserved")


def install_smbclient(config: SetupConfig) -> None:
    """Install SMB/CIFS client packages for accessing network shares.
    
    Installs packages needed for file managers (like Thunar for XFCE) to 
    connect to SMB/Samba shares. Includes:
    - cifs-utils: Core SMB/CIFS mounting utilities
    - smbclient: Command-line SMB client
    - gvfs-backends: GNOME VFS backends for file manager integration
    """
    packages = ["cifs-utils", "smbclient"]
    if config.include_desktop:
        packages.append("gvfs-backends")
    
    missing = missing_packages(packages)
    if not missing:
        print("  ✓ SMB client packages already installed")
        return

    os.environ["DEBIAN_FRONTEND"] = "noninteractive"
    run(["apt-get", *APT_LOCK_OPTIONS, "install", "-y", "-qq", *missing])

    print(f"  ✓ SMB client packages installed ({', '.join(missing)})")
    if config.include_desktop:
        print("    File managers can now browse and mount SMB/Samba shares")


def configure_dark_theme(config: SetupConfig) -> None:
    """Configure desktop environment to use dark theme.
    
    Configures dark theme settings for supported desktop environments:
    - XFCE: Sets GTK appearance while preserving window-manager preferences
    - LXQt: Sets Qt theme to dark
    - Cinnamon: Sets GTK and window manager themes
    - i3: Informational message (requires manual configuration)
    """
    if not config.dark_theme:
        return

    if is_dry_run():
        print(f"  [DRY-RUN] Would configure {config.desktop.upper()} dark theme")
        return
    
    if config.desktop == "xfce":
        xsettings_xml = """<?xml version="1.0" encoding="UTF-8"?>
<channel name="xsettings" version="1.0">
  <property name="Net" type="empty">
    <property name="ThemeName" type="string" value="Adwaita-dark"/>
    <property name="IconThemeName" type="string" value="Adwaita"/>
  </property>
</channel>
"""
        apply_home_settings(config.username, [
            ("merge-xfce", f"{_XFCE_CHANNELS}/xsettings.xml", xsettings_xml),
            ("clean-xfwm", f"{_XFCE_CHANNELS}/xfwm4.xml", ""),
        ])
        print("  ✓ XFCE configured with dark theme (Adwaita-dark)")
        
    elif config.desktop == "lxqt":
        lxqt_config = """[General]
theme=kvantum-dark
icon_theme=breeze-dark

[Qt]
style=kvantum-dark
"""
        apply_home_settings(config.username, [("write", ".config/lxqt/lxqt.conf", lxqt_config)])
        print("  ✓ LXQt configured with dark theme")
        print("    Note: Install kvantum theme packages for best results")
        
    elif config.desktop == "cinnamon":
        safe_username = shlex.quote(config.username)
        # Configure Cinnamon dark theme using gsettings in a single dbus session
        gsettings_script = f"""
sudo -u {safe_username} sh -c 'eval $(dbus-launch --sh-syntax) && \\
gsettings set org.cinnamon.desktop.interface gtk-theme "Adwaita-dark" && \\
gsettings set org.cinnamon.desktop.wm.preferences theme "Adwaita-dark" && \\
gsettings set org.cinnamon.theme name "Adwaita-dark"'
"""
        run(gsettings_script, check=False)
        print("  ✓ Cinnamon configured with dark theme (Adwaita-dark)")
        
    elif config.desktop == "i3":
        print("  ℹ i3 window manager detected")
        print("    Dark theme configuration requires manual i3 config file editing")
        print("    Edit ~/.config/i3/config to customize colors")
    
    else:
        print(f"  ℹ Dark theme configuration not implemented for {config.desktop}")
