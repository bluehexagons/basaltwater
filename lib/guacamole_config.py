"""Fixed, non-secret configuration for the optional Guacamole desktop."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import TYPE_CHECKING

from lib.validators import validate_username
from lib.machine_state import can_manage_system_services

if TYPE_CHECKING:
    from lib.config import SetupConfig

PACKAGE_NAME = "basaltwater-guacamole"
BUILD_REPOSITORY = "bluehexagons/basaltwater-guacamole"
RELEASE_ROOT = "/opt/basaltwater-guacamole"
# Configurations saved before runtime selection refer to this package implicitly.
LEGACY_BUILD_VERSION = "1.6.0-bw2"
RELEASE = f"{RELEASE_ROOT}/{LEGACY_BUILD_VERSION}"
_BUILD_PATTERN = re.compile(r"1(?:\.(?:0|[1-9][0-9]{0,4})){2}-bw[1-9][0-9]{0,4}")
CONFIG = "/etc/basaltwater/guacamole.json"
HTTP_SOCKET = "/run/basaltwater-guacamole/http.sock"
RDP_SOCKET = "/run/basaltwater-guacamole-rdp/rdp.sock"
SERVICE = "basaltwater-guacamole"
RDP_SERVICE = "basaltwater-guacamole-rdp"
SSH_SERVICE = "basaltwater-guacamole-ssh"
SSH_SOCKET = f"/run/{SSH_SERVICE}/ssh.sock"
SSH_CONFIG = "/etc/basaltwater/guacamole-sshd.conf"
SSH_HOST_KEY = "/etc/basaltwater/guacamole-ssh/host_ed25519"
UNIT_MARKER = "# Managed by basaltwater Guacamole"


@dataclass(frozen=True)
class GuacamoleBuild:
    version: str

    def __post_init__(self) -> None:
        if (not isinstance(self.version, str) or not _BUILD_PATTERN.fullmatch(self.version)
                or self.order < (1, 6, 0, 2)):
            raise ValueError("Expected a supported Guacamole build version with RDP and SSH support")

    @property
    def order(self) -> tuple[int, ...]:
        return tuple(map(int, self.version.replace("-bw", ".").split(".")))

    @property
    def upstream_version(self) -> str:
        return self.version.split("-", 1)[0]

    @property
    def package_version(self) -> str:
        return self.version.replace("-bw", "-1+bw")

    @property
    def package_name(self) -> str:
        if self.version == LEGACY_BUILD_VERSION:
            return PACKAGE_NAME
        return f"{PACKAGE_NAME}-runtime-{self.version}"

    @property
    def filename(self) -> str:
        return f"{self.package_name}_{self.package_version}_trixie_amd64.deb"

    @property
    def directory(self) -> Path:
        return Path(RELEASE_ROOT) / self.version


def validate_guacamole_settings(config: SetupConfig, *, complete: bool = True) -> None:
    """Validate a complete plan, allowing partial configuration before patch merge."""
    if config.guacamole is not None and type(config.guacamole) is not bool:
        raise ValueError("guacamole must be boolean")
    if not config.guacamole:
        return
    if (config.username == "root" or not validate_username(config.username)
            or config.system_type in {"server_proxmox", "server_wsl", "agent_cachyos", "custom_steps"}):
        raise ValueError("--guacamole requires a non-root Debian workstation/server account")
    if config.harden_user:
        raise ValueError("--guacamole requires Unix password login and cannot be combined with --harden-user")
    if complete and (config.web_panel_port is None or not config.enable_ssl or config.disable_web_panel):
        raise ValueError("--guacamole requires --web-panel and --ssl")
    if complete and config.enable_rdp and config.rdp_bind_address not in {"0.0.0.0", "127.0.0.1"}:
        raise ValueError("--guacamole requires XRDP to accept local IPv4 connections")
    if complete and config.machine_type != "auto" and not can_manage_system_services(config.machine_type):
        raise ValueError("--guacamole requires a machine that can manage system services")
