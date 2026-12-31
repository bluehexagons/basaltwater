#!/usr/bin/env python3

from __future__ import annotations

import argparse
from typing import Any


from lib.config import (
    AGENT_TOOLS,
    BROWSER_AUTOMATION_PROVIDERS,
    SETUP_BROWSERS,
    WEB_PANEL_DEFAULT_PORT_SENTINEL,
    DEVICE_PAIRING_PROVIDERS,
    EDITORS,
    GIT_ACCESS_POLICIES,
    GODOT_BUNDLES,
    MACHINE_TYPES,
    WEB_INTERFACES,
)
from lib.kiosk_config import parse_kiosk_destination
from lib.notifications import NOTIFICATION_LEVELS
from lib.publishing.config import PUBLISHING_TOOLS
from lib.software_options import SOFTWARE_OPTIONS
from lib.validation import validate_network_port, validate_vm_storage_name


def _approval_panel_port(value: str) -> int:
    return validate_network_port(int(value), "Approval panel port", minimum=1024)


class CommaSeparatedChoicesAction(argparse.Action):
    """Append one or more comma-separated values while preserving order."""

    def __init__(self, option_strings, dest, allowed_values=(), **kwargs):
        self.allowed_values = tuple(allowed_values)
        super().__init__(option_strings, dest, **kwargs)

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: str,
        option_string: str | None = None,
    ) -> None:
        selected = list(getattr(namespace, self.dest, None) or [])
        for raw_value in str(values).split(","):
            value = raw_value.strip().lower()
            if not value:
                parser.error(f"{option_string or self.dest} cannot contain an empty value")
            if self.allowed_values and value not in self.allowed_values:
                choices = ", ".join(str(choice) for choice in self.allowed_values)
                parser.error(
                    f"argument {option_string or self.dest}: invalid choice: {value!r} "
                    f"(choose from {choices})"
                )
            if value not in selected:
                selected.append(value)
        setattr(namespace, self.dest, selected)


class RemovedSetupOptionAction(argparse.Action):
    """Reject a removed setup option and explain its replacement."""

    def __call__(self, parser, namespace, values, option_string=None):
        parser.error(f"{option_string} was removed: {self.const}")


class AptToolBundleAction(argparse.Action):
    """Expand an opt-in Debian tool bundle into ordinary saved APT packages."""

    def __call__(self, parser, namespace, values, option_string=None):
        del parser, values, option_string
        selected = list(getattr(namespace, self.dest, None) or [])
        for package in self.const:
            if package not in selected:
                selected.append(package)
        setattr(namespace, self.dest, selected)


class VMDiskSettingAction(argparse.Action):
    """Set a VM-wide disk default or one logical disk override."""

    def __init__(self, option_strings, dest, setting: str, **kwargs):
        if setting not in {"discard", "ssd", "backup"}:
            raise ValueError(f"Unsupported VM disk setting: {setting}")
        self.setting = setting
        super().__init__(option_strings, dest, **kwargs)

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: str | None,
        option_string: str | None = None,
    ) -> None:
        del parser
        enabled = not str(option_string or "").startswith("--no-")
        if values is None:
            setattr(namespace, self.dest, enabled)
            return

        specs = [
            list(spec)
            for spec in getattr(namespace, "vm_disk_settings", None) or []
        ]
        matching = next((spec for spec in specs if spec and spec[0] == values), None)
        if matching is None:
            matching = [values]
            specs.append(matching)
        prefix = f"{self.setting}="
        matching[:] = [
            part
            for part in matching
            if not part.startswith(prefix)
        ]
        matching.append(f"{self.setting}={'on' if enabled else 'off'}")
        setattr(namespace, "vm_disk_settings", specs)


from lib.plugin_registry import get_system_type_names


class _DeploySpecActionBase(argparse.Action):
    """Base class for parsing deployment spec/repository pairs."""
    flag_name = "--deploy"
    set_deploy_latest = False

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: str | list[str],
        option_string: str | None = None,
    ) -> None:
        raw_values = [values] if isinstance(values, str) else values
        if len(raw_values) % 2 != 0:
            parser.error(f"{self.flag_name} requires DOMAIN_OR_PATH and GIT_URL pairs")

        if self.set_deploy_latest:
            setattr(namespace, "deploy_latest", True)

        deploy_specs = list(getattr(namespace, "deploy_specs", None) or [])
        for index in range(0, len(raw_values), 2):
            deploy_specs.append([raw_values[index], raw_values[index + 1]])
        setattr(namespace, "deploy_specs", deploy_specs)


class DeploySpecAction(_DeploySpecActionBase):
    """Parse deployment specs for --deploy flag."""
    pass


class DeployLatestSpecAction(_DeploySpecActionBase):
    """Parse deployment specs for --deploy-latest flag, also enabling latest-version policy."""
    flag_name = "--deploy-latest"
    set_deploy_latest = True


def _add_toggle(parser: argparse.ArgumentParser, flag: str, *, for_remote: bool, **options: Any) -> None:
    """Add an on/off choice that stays None when a controller command omits it.

    The target receives resolved settings, so there the flag is a plain switch.
    """
    parser.add_argument(
        flag,
        action="store_true" if for_remote else argparse.BooleanOptionalAction,
        default=False if for_remote else None,
        **options,
    )


def _add_target_arguments(parser: argparse.ArgumentParser, *, include_system_type: bool, include_host: bool) -> None:
    """Identify the machine, for commands on the controller."""
    if include_system_type:
        parser.add_argument(
            "system_type",
            choices=get_system_type_names(),
            help="Type of system to set up",
        )
    if include_host:
        parser.add_argument(
            "host",
            help=(
                "IP address or hostname of the remote host; with --provision-on, "
                "use IPv4 or IPv4/PREFIX (bare IPv4 defaults to /24)"
            ),
        )
        parser.add_argument("username", nargs="?", default=None,
                           help="Username (defaults to current user)")
    parser.add_argument("-k", "--key", dest="ssh_key", help="SSH private key path")
    parser.add_argument(
        "--workspace",
        help="Workspace root for saved setups, credentials, known_hosts, and history"
    )


def _add_account_arguments(parser: argparse.ArgumentParser, *, for_remote: bool) -> None:
    """Setup account, sudo policy and SSH login."""
    parser.add_argument(
        "-p",
        "--password",
        help=(
            "User password; a command-line value may appear in shell history "
            "and process arguments"
        ),
    )
    sudo_group = parser.add_mutually_exclusive_group()
    sudo_group.add_argument("--no-sudo", dest="no_sudo", action="store_true", default=None,
                            help="Remove direct sudo, privileged groups and polkit access for the agent or runner VM account")
    sudo_group.add_argument("--sudo", dest="no_sudo", action="store_false", default=None,
                            help="Restore password-required sudo for a previously restricted VM account")
    _add_toggle(
        parser, "--nopasswd", for_remote=for_remote,
        help=(
            "Enable or disable unrestricted passwordless sudo for the non-root "
            "VM setup user (capability/compatibility mode; disabled by default)"
        ),
    )
    _add_toggle(
        parser, "--harden-agent", for_remote=for_remote,
        help=(
            "Remove privileged supplementary groups and apply the hardened "
            "coding-agent policy; cannot be combined with --nopasswd"
        ),
    )
    _add_toggle(
        parser, "--harden-user", for_remote=for_remote,
        help=(
            "Also lock password login, make the home private, remove sensitive "
            "system-data and device groups, disable SSH forwarding/user rc, "
            "and disable user lingering; implies --harden-agent and cannot "
            "be combined with --rdp"
        ),
    )
    parser.add_argument("-t", "--timezone", help="Timezone (defaults to the controller timezone, falling back to UTC)")
    parser.add_argument(
        "--ssh", dest="install_ssh", action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Manage key-only SSH on CachyOS; local setup detects current state, "
            "while remote-controller setup enables it by default"
        ),
    )
    parser.add_argument(
        "--ssh-password-auth", action=argparse.BooleanOptionalAction,
        default=False,
        help="Allow permanent SSH password authentication (CachyOS; requires --ssh and private access)",
    )
    parser.add_argument(
        "--ssh-password-window", type=int, choices=range(1, 61), metavar="MINUTES",
        help="Open a one-shot SSH password window for 1-60 minutes (CachyOS; requires --ssh and private access)",
    )


def _add_network_arguments(parser: argparse.ArgumentParser) -> None:
    """Hostname, addresses and interface."""
    parser.add_argument(
        "--hostname",
        dest="system_hostname",
        metavar="NAME",
        help="Set the target system hostname",
    )
    parser.add_argument(
        "--mdns",
        dest="enable_mdns",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Advertise the target hostname on the local network as NAME.local "
            "using Avahi/mDNS"
        ),
    )
    parser.add_argument(
        "--ip",
        dest="static_ipv4",
        metavar="ADDRESS/PREFIX",
        help="Configure a static IPv4 address in CIDR notation (for example, 192.168.1.10/24)",
    )
    parser.add_argument(
        "--ipv6",
        dest="static_ipv6",
        metavar="ADDRESS/PREFIX",
        help="Configure a static IPv6 address in CIDR notation",
    )
    parser.add_argument(
        "--gateway",
        dest="network_gateway4",
        metavar="IP",
        help="IPv4 default gateway; requires --ip or a --provision-on target",
    )
    parser.add_argument(
        "--gateway6",
        dest="network_gateway6",
        metavar="IP",
        help="IPv6 default gateway; requires --ipv6",
    )
    parser.add_argument(
        "--dns",
        dest="network_dns",
        action="append",
        metavar="IP",
        help="DNS server address; repeat for multiple IPv4 or IPv6 servers",
    )
    parser.add_argument(
        "--network-interface",
        dest="network_interface",
        metavar="INTERFACE",
        help="Interface to configure (default: interface carrying the default route)",
    )
    parser.add_argument(
        "--activate-network",
        action="store_true",
        help=(
            "Safely activate requested addresses during setup, verify SSH on each "
            "new address, and persist only after verification"
        ),
    )


def _add_machine_arguments(parser: argparse.ArgumentParser) -> None:
    """Machine type and node-level policy."""
    parser.add_argument("--machine", dest="machine_type",
                       choices=MACHINE_TYPES,
                       default=None,
                       help="Machine type override. Defaults to auto-detection "
                            "on the target; Proxmox provisioning defaults to a VM.")
    parser.add_argument(
        "--proxmox-balloon-target",
        dest="proxmox_balloon_target",
        type=int,
        default=argparse.SUPPRESS,
        metavar="PERCENT",
        help=(
            "Override the automatic Proxmox node balloon target (1-95; "
            "automatic policy reserves at least 20%% or 2 GiB)"
        ),
    )
    parser.add_argument(
        "--control-plane",
        action="store_true",
        help="Install common administrator and Linux control-plane tools in addition to the selected profile",
    )


def _add_access_arguments(parser: argparse.ArgumentParser) -> None:
    """Trusted sources for managed inbound services."""
    ssh_source_group = parser.add_mutually_exclusive_group()
    ssh_source_group.add_argument(
        "--ssh-access-source",
        dest="ssh_access_sources",
        action="append",
        metavar="IP_OR_CIDR",
        help="Allow trusted SSH ingress from this IP or CIDR in addition to generic access sources; repeat as needed",
    )
    ssh_source_group.add_argument(
        "--no-ssh-access-source",
        dest="clear_ssh_access_sources",
        action="store_true",
        help="Clear saved SSH-only access sources",
    )
    access_source_group = parser.add_mutually_exclusive_group()
    access_source_group.add_argument(
        "--access-source",
        dest="access_sources",
        action="extend",
        nargs="+",
        metavar="IP_OR_CIDR",
        help=(
            "Allow managed inbound services only from one or more IPs/CIDRs; "
            "accepts multiple values and may be repeated"
        ),
    )
    access_source_group.add_argument(
        "--no-access-source",
        dest="clear_access_sources",
        action="store_true",
        help="Clear saved generic access sources",
    )
    parser.add_argument(
        "--lan-access",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Allow managed inbound services from the target-adjacent private LAN. "
            "CachyOS uses the single default-route IPv4 subnet; Debian uses "
            "IPv4 /24 or IPv6 ULA /64 unless an explicit static prefix is set"
        ),
    )


def _add_storage_arguments(parser: argparse.ArgumentParser, *, for_remote: bool) -> None:
    """Named disks, mounts and caches."""
    parser.add_argument(
        "--storage",
        dest="container_storage",
        action="append",
        nargs="+",
        metavar="STORAGE",
        help=(
            "Guest storage: root [POOL] AMOUNT, NAME [POOL] AMOUNT for a VM "
            "data disk, or template [POOL] for LXC; repeat as needed"
            if not for_remote
            else argparse.SUPPRESS
        ),
    )
    parser.add_argument(
        "--storage-mount",
        dest="storage_mounts",
        action="append",
        nargs="+",
        metavar="MOUNT",
        help=(
            "Prepare a named VM data disk at an empty path: NAME PATH "
            "[ext4|xfs|btrfs] [empty] [compress=zstd[:LEVEL]]; "
            "/home is supported for new VMs; "
            "repeat as needed"
            if not for_remote
            else argparse.SUPPRESS
        ),
    )
    parser.add_argument(
        "--storage-cache",
        dest="storage_caches",
        action="append",
        nargs="+",
        metavar="CACHE",
        help=(
            "Cache a named VM data disk with another named disk: "
            "DATA_NAME CACHE_NAME [writethrough|writeback]; cache disks are "
            "consumed by LVM and are not mounted separately"
            if not for_remote
            else argparse.SUPPRESS
        ),
    )
    if not for_remote:
        parser.add_argument(
            "--no-storage-cache",
            dest="removed_storage_caches",
            action="append",
            metavar="DATA_NAME",
            help=(
                "Detach the cache from a saved VM data disk and keep its data; "
                "repeat as needed"
            ),
        )
    placement = parser.add_mutually_exclusive_group()
    placement.add_argument(
        "--storage-use",
        dest="storage_uses",
        action="append",
        nargs="+",
        metavar="USE",
        help=(
            "Keep the login user's tool caches or test captures on a mounted VM "
            "data disk: NAME [caches] [artifacts]; without a use, artifacts, "
            "plus caches when the disk has an SSD cache"
        ),
    )
    placement.add_argument(
        "--no-storage-use",
        dest="storage_uses",
        action="store_const",
        const=[],
        help="Return caches and test captures to the root disk",
    )


def _add_swap_arguments(parser: argparse.ArgumentParser) -> None:
    """Swap areas and kernel swap settings."""
    parser.add_argument(
        "--swap-mode",
        choices=("auto", "preserve", "none"),
        default=argparse.SUPPRESS,
        help=(
            "Swap ownership policy: auto creates a root swap file only when no "
            "swap exists, preserve leaves areas alone, and none removes only "
            "Basaltwater-managed areas"
        ),
    )
    parser.add_argument(
        "--swap-file",
        dest="swap_files",
        action="append",
        nargs="+",
        metavar="SWAP",
        help="Managed swap file: NAME PATH SIZE [priority=N]; repeat as needed",
    )
    parser.add_argument(
        "--swap-device",
        dest="swap_devices",
        action="append",
        nargs="+",
        metavar="SWAP",
        help=(
            "Managed swap block device: NAME SOURCE [priority=N] "
            "[discard=off|once|pages|both]; SOURCE may name a declared VM disk"
        ),
    )
    parser.add_argument(
        "--swap-zram",
        dest="swap_zram",
        action="append",
        nargs="+",
        metavar="SWAP",
        help="Managed compressed-RAM swap: NAME SIZE [priority=N] [algorithm=TOKEN]",
    )
    parser.add_argument(
        "--swappiness",
        type=int,
        default=argparse.SUPPRESS,
        metavar="N",
        help="Linux vm.swappiness value (0-200)",
    )
    parser.add_argument(
        "--zswap",
        action=argparse.BooleanOptionalAction,
        default=argparse.SUPPRESS,
        help="Enable or disable the Linux zswap compressed swap cache",
    )
    parser.add_argument(
        "--zswap-max-pool-percent",
        type=int,
        default=argparse.SUPPRESS,
        metavar="N",
        help="Maximum percentage of RAM used by zswap (1-50)",
    )
    resume_group = parser.add_mutually_exclusive_group()
    resume_group.add_argument(
        "--swap-resume",
        default=argparse.SUPPRESS,
        metavar="NAME",
        help="Use one managed swap device as the hibernation resume device",
    )
    resume_group.add_argument(
        "--no-swap-resume",
        dest="swap_resume",
        action="store_const",
        const="",
        default=argparse.SUPPRESS,
        help="Remove the managed hibernation resume-device configuration",
    )
    parser.add_argument(
        "--swap-initialize",
        action="append",
        default=argparse.SUPPRESS,
        metavar="NAME",
        help=(
            "Authorize initialization of a blank direct --swap-device once; "
            "named newly provisioned VM disks do not require this flag"
        ),
    )


def _add_label_arguments(parser: argparse.ArgumentParser, *, for_remote: bool) -> None:
    """Name and tags for the saved setup."""
    parser.add_argument("--name", dest="friendly_name", help="Friendly name for this configuration")
    if not for_remote:
        parser.add_argument("--tags", dest="tags", help="Comma-separated list of tags for this configuration")


def _add_provisioning_arguments(parser: argparse.ArgumentParser) -> None:
    """Create the setup target on a Proxmox node."""
    parser.add_argument(
        "--provision-on",
        dest="hosted_node",
        metavar="HOST",
        help="Create the setup target on this Proxmox node or registered host",
    )
    parser.add_argument(
        "--provision-user",
        dest="hosted_user",
        default=argparse.SUPPRESS,
        metavar="USER",
        help="SSH user for Proxmox node (default: root)",
    )
    parser.add_argument(
        "--provision-key",
        dest="hosted_key",
        default=argparse.SUPPRESS,
        metavar="PATH",
        help="SSH key for Proxmox node (default: saved host key, --key, or SSH config)",
    )
    parser.add_argument(
        "--bridge",
        dest="hosted_bridge",
        metavar="NAME",
        help="Proxmox bridge for the new guest (default: node default-route bridge)",
    )
    parser.add_argument(
        "--autostart",
        dest="guest_autostart",
        action=argparse.BooleanOptionalAction,
        default=argparse.SUPPRESS,
        help="Start the guest at Proxmox node boot (default: enabled for new guests)",
    )
    parser.add_argument(
        "--start-order", dest="guest_start_order", type=int,
        default=argparse.SUPPRESS, metavar="N",
        help="Guest startup order at node boot (non-negative; lower starts first)",
    )
    parser.add_argument(
        "--start-delay", dest="guest_start_delay", type=int,
        default=argparse.SUPPRESS, metavar="SECONDS",
        help="Delay after starting this guest before starting the next guest",
    )
    parser.add_argument(
        "--shutdown-timeout", dest="guest_shutdown_timeout", type=int,
        default=argparse.SUPPRESS, metavar="SECONDS",
        help="Proxmox guest shutdown timeout during node shutdown",
    )
    parser.add_argument(
        "--protection", dest="guest_protection",
        action=argparse.BooleanOptionalAction,
        default=argparse.SUPPRESS,
        help="Protect the guest against accidental deletion (default: disabled for new guests)",
    )
    parser.add_argument(
        "--memory",
        dest="container_memory",
        metavar="SIZE",
        help="Provisioned guest memory (e.g. 2G, 1.5G, 512M)",
    )
    parser.add_argument(
        "--balloon-min",
        dest="vm_balloon_min",
        metavar="SIZE",
        help=(
            "Provisioned VM balloon minimum (decimals allowed); defaults "
            "to --memory for fixed allocation"
        ),
    )
    parser.add_argument(
        "--balloon-shares",
        dest="vm_balloon_shares",
        type=int,
        default=argparse.SUPPRESS,
        metavar="N",
        help="Relative memory priority for a ballooned VM (1-50000; default: 1000)",
    )
    parser.add_argument(
        "--allow-memory-overcommit",
        action="store_true",
        default=argparse.SUPPRESS,
        help=(
            "Allow running VM memory floors to exceed the Proxmox node "
            "balloon target"
        ),
    )
    parser.add_argument(
        "--cores",
        dest="container_cores",
        type=int,
        default=argparse.SUPPRESS,
        metavar="N",
        help="Provisioned guest CPU cores (default: 1)",
    )
    parser.add_argument(
        "--cpu-type",
        dest="vm_cpu_type",
        default=argparse.SUPPRESS,
        metavar="MODEL",
        help=(
            "Proxmox VM CPU model (default: host; use a common x86-64-* "
            "model when migration compatibility is more important)"
        ),
    )
    parser.add_argument(
        "--disk-discard",
        "--no-disk-discard",
        dest="vm_disk_discard",
        action=VMDiskSettingAction,
        setting="discard",
        nargs="?",
        default=argparse.SUPPRESS,
        metavar="NAME",
        help=(
            "Expose discard/TRIM on provisioned VM disks; optionally name "
            "root or a declared data disk to override only that device "
            "(default: enabled)"
        ),
    )
    parser.add_argument(
        "--disk-ssd",
        "--no-disk-ssd",
        dest="vm_disk_ssd",
        action=VMDiskSettingAction,
        setting="ssd",
        nargs="?",
        default=argparse.SUPPRESS,
        metavar="NAME",
        help=(
            "Advertise provisioned VM disks as SSDs; optionally name root "
            "or a declared data disk to override only that device (default: "
            "disabled; enable only for SSD-like backing storage)"
        ),
    )
    parser.add_argument(
        "--disk-backup",
        "--no-disk-backup",
        dest="vm_disk_backup",
        action=VMDiskSettingAction,
        setting="backup",
        nargs="?",
        default=argparse.SUPPRESS,
        metavar="NAME",
        help=(
            "Include provisioned VM disks in Proxmox backups; optionally "
            "name root or a declared data disk (default: enabled for "
            "non-swap disks and disabled for swap disks)"
        ),
    )
    parser.add_argument(
        "--base",
        dest="container_base",
        default=argparse.SUPPRESS,
        metavar="NAME",
        help="Base OS family for the LXC template or VM image catalog (default: debian)",
    )
    parser.add_argument(
        "--image",
        dest="vm_image",
        default=None,
        metavar="SOURCE",
        help=(
            "VM cloud image override: HTTPS URL to a qcow2, or a Proxmox "
            "storage reference like 'local:import/foo.qcow2'. Used by VM "
            "provisioning. Defaults to the curated Debian catalog "
            "(lib/cloud_images.py)."
        ),
    )
    parser.add_argument(
        "--image-sha512",
        dest="vm_image_sha512",
        metavar="HEX",
        help=(
            "Expected SHA-512 for a custom HTTPS VM image (128 hexadecimal "
            "characters); required with --image SOURCE URL"
        ),
    )
    parser.add_argument(
        "--image-storage",
        dest="vm_image_storage",
        default=None,
        metavar="STORAGE",
        help=(
            "Storage for downloaded VM images; prefers the 'import' content "
            "type and falls back to 'iso' (default: auto-detect)"
        ),
    )


def _add_remote_identity_arguments(parser: argparse.ArgumentParser) -> None:
    """Identify the setup once it runs on its target."""
    parser.add_argument("--target-host", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--system-type", dest="system_type",
                       choices=get_system_type_names(),
                       help="System type to setup")
    parser.add_argument("--username", default=None,
                       help="Username (defaults to current user, not used for server_proxmox)")


def _add_desktop_arguments(parser: argparse.ArgumentParser, *, for_remote: bool) -> None:
    """Desktop session, RDP and graphical applications."""
    parser.add_argument("--rdp", dest="enable_rdp",
                       action=argparse.BooleanOptionalAction,
                       default=False if for_remote else None,
                       help="Enable RDP/XRDP setup" + ("" if for_remote else " (default: disabled)"))
    parser.add_argument(
        "--rdp-existing-password",
        action="store_true",
        help="For a local setup, use the existing password of the existing desktop account without exposing it on the command line",
    )
    parser.add_argument(
        "--rdp-bind-address",
        metavar="IP",
        help="IP address XRDP listens on (default: 0.0.0.0)",
    )
    rdp_source_group = parser.add_mutually_exclusive_group()
    rdp_source_group.add_argument(
        "--rdp-source",
        dest="rdp_allowed_sources",
        action="append",
        metavar="IP_OR_CIDR",
        help="Allow RDP only from this IP or CIDR; repeat as needed. "
             "Without this flag, RDP remains globally reachable through UFW.",
    )
    rdp_source_group.add_argument(
        "--no-rdp-source",
        dest="clear_rdp_sources",
        action="store_true",
        help="Clear RDP source defaults and allow the normal unrestricted policy",
    )
    parser.add_argument(
        "--rdp-clipboard",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Allow RDP clipboard redirection (default: enabled)",
    )
    parser.add_argument(
        "--rdp-drive-redirection",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Allow RDP drive, printer, and device redirection (default: disabled)",
    )
    parser.add_argument(
        "--rdp-audio",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Allow RDP audio redirection (default: disabled)",
    )
    for flag, nargs in (
        ("--rdp-max-sessions", None),
        ("--rdp-disconnected-timeout", None),
        ("--rdp-kill-disconnected", 0),
        ("--no-rdp-kill-disconnected", 0),
    ):
        parser.add_argument(
            flag, nargs=nargs, action=RemovedSetupOptionAction,
            const="desktops now use one shared session which persists until logout; remove this option",
            default=argparse.SUPPRESS, help=argparse.SUPPRESS,
        )
    parser.add_argument(
        "--rdp-idle-timeout",
        type=int,
        metavar="SECONDS",
        help="Seconds before disconnecting an idle session; 0 disables (default: 0)",
    )
    parser.add_argument("--desktop", choices=["xfce", "i3", "cinnamon", "lxqt"],
                       default=None,
                       help="Environment for the one shared desktop session (default: xfce)")
    parser.add_argument("--browser", dest="browsers",
                       action="append",
                       choices=SETUP_BROWSERS,
                       help="Web browser to install (can be used multiple times; profile defaults vary)")
    parser.add_argument(
        "--editor",
        choices=EDITORS,
        metavar="EDITOR",
        help="Install an explicit graphical editor (geany or vscode; desktop setups only)",
    )
    _add_toggle(
        parser, "--flatpak", for_remote=for_remote, dest="use_flatpak",
        help="Install desktop apps via Flatpak when available (non-containerized environments)",
    )
    _add_toggle(
        parser, "--office", for_remote=for_remote, dest="install_office",
        help="Install LibreOffice (desktop only)",
    )


def _add_package_arguments(parser: argparse.ArgumentParser, *, for_remote: bool) -> None:
    """Distribution packages, package bundles and theme."""
    parser.add_argument("--apt-install", dest="apt_packages",
                       action="append",
                       metavar="PACKAGE",
                       help="Install package via apt (can be used multiple times)")
    for flag, packages, description in (
        ("--container-tools", ("podman", "uidmap", "passt", "slirp4netns", "fuse-overlayfs"),
         "Install rootless Podman and its user-namespace/network/storage helpers (Debian APT setup)"),
        ("--debug-tools", ("gdb", "strace", "valgrind", "ccache", "ninja-build"),
         "Install native debugging and build-cache tools (Debian APT setup)"),
        ("--pdf-tools", ("poppler-utils",),
         "Install PDF metadata, text extraction and page rendering tools (Debian APT setup)"),
    ):
        parser.add_argument(
            flag, dest="apt_packages", action=AptToolBundleAction,
            nargs=0, const=packages, help=description,
        )
    parser.add_argument(
        "--podman-ipv4-only", action=argparse.BooleanOptionalAction, default=None,
        help="Use IPv4 for Podman pasta networking on hosts with broken IPv6 connectivity",
    )
    parser.add_argument("--flatpak-install", dest="flatpak_packages",
                       action="append",
                       metavar="PACKAGE",
                       help="Install package via flatpak (can be used multiple times)")

    _add_toggle(
        parser, "--dark", for_remote=for_remote, dest="dark_theme",
        help="Configure desktop to use dark theme",
    )
    parser.add_argument(
        "--refresh-packages",
        action="store_true",
        help=(
            "Refresh APT and explicitly update versioned runtimes; normally "
            "unchanged setup work is reused on reruns"
        ),
    )


def _add_software_arguments(parser: argparse.ArgumentParser, *, for_remote: bool) -> None:
    """Software from the shared option table."""
    for option in SOFTWARE_OPTIONS:
        switch = for_remote or not option.opt_out
        parser.add_argument(
            option.flag,
            dest=option.field,
            action="store_true" if switch else argparse.BooleanOptionalAction,
            default=False if for_remote else None,
            help=option.help,
        )
    parser.add_argument(
        "--update-nvm-npm", metavar="NODE_VERSION|off",
        help="Bring npm on one installed NVM Node version up to the Pacman npm version, or stop updating it (agent_cachyos)",
    )
    parser.add_argument(
        "--godot-bundle",
        dest="godot_bundles",
        action="append",
        choices=GODOT_BUNDLES,
        metavar="BUNDLE",
        help=(
            "Install a Godot workflow bundle; repeat as needed "
            "(currently: web, publishing; also enables --godot)"
        ),
    )


def _add_live_check_arguments(parser: argparse.ArgumentParser) -> None:
    """Scheduled checks of public services and sites."""
    live_checks = parser.add_mutually_exclusive_group()
    live_checks.add_argument("--live-checks", action="append", nargs="?", const="auto", metavar="GIT_URL",
                             help="Run live_checks from basaltwater.json on their schedule and report failures, for "
                                  "your projects checked out on this machine (auto, the default) or for this "
                                  "repository; runs their code as the setup account; repeat to combine")
    live_checks.add_argument("--no-live-checks", dest="live_checks", action="store_const", const=[],
                             help="Remove the scheduled live checks")


def _add_publishing_arguments(parser: argparse.ArgumentParser) -> None:
    """Game and release publishing."""
    parser.add_argument("--publishing-tool", dest="publishing_tools", action="append", choices=PUBLISHING_TOOLS,
                        help="Install a Debian VM publishing tool independently of Godot; repeat for butler and steamcmd")
    publishing_storage = parser.add_mutually_exclusive_group()
    publishing_storage.add_argument("--publishing-storage", metavar="DISK", type=validate_vm_storage_name,
                                    help="Use a named VM data disk with --storage-mount for new GitHub publishing destinations")
    publishing_storage.add_argument("--no-publishing-storage", dest="publishing_storage", action="store_const", const="",
                                    help="Use local storage by default for new GitHub publishing destinations")
    parser.add_argument("--publishing-client", action="store_true",
                        help="Install the basaltw launcher for build recipes on a managed Debian host")
    parser.add_argument("--publishing-inbox", nargs=3, metavar=("INCOMING", "RELEASES", "READ_GROUP"),
                        help="Automatically verify build submissions from a writable Samba inbox into a release directory")


def _add_agent_tool_arguments(parser: argparse.ArgumentParser, *, for_remote: bool) -> None:
    """Coding agents, their integrations and browser automation."""
    parser.add_argument("--gh", dest="agent_tools", action="append_const", const="gh",
                        help="Install GitHub CLI")
    parser.add_argument("--no-gh", dest="no_agent_tools", action="append_const", const="gh",
                        help="Clear the default or saved GitHub CLI selection")

    # Agent profiles default only to GitHub CLI; providers are explicit.
    parser.add_argument("--codex", dest="agent_tools", action="append_const", const="codex",
                        help="Install Codex CLI; combine with --claude and --opencode as needed")
    parser.add_argument("--claude", dest="agent_tools", action="append_const", const="claude",
                        help="Install Claude Code")
    parser.add_argument(
        "--experimental-claude-tasks",
        action=argparse.BooleanOptionalAction,
        default=False if for_remote else None,
        help=(
            "Record opt-in for highly experimental, live-untested Claude task support; "
            "requires appropriate Anthropic approval or separately billed API usage. "
            "No Claude executor is available yet; tasks remain Codex-only"
        ),
    )
    parser.add_argument("--opencode", dest="agent_tools", action="append_const", const="opencode",
                        help="Install OpenCode")
    parser.add_argument("--antigravity", dest="agent_tools", action="append_const", const="antigravity",
                        help="Install Google Antigravity CLI (Debian agents, CachyOS, or Ubuntu WSL)")
    parser.add_argument(
        "--antigravity-keyring", action=argparse.BooleanOptionalAction,
        default=False if for_remote else None,
        help="Provision desktop Secret Service for --antigravity on Debian (off by default)",
    )
    parser.add_argument(
        "--agent-tool",
        dest="agent_tools",
        action=CommaSeparatedChoicesAction,
        allowed_values=AGENT_TOOLS,
        metavar="TOOL",
        help=(
            "Install comma-separated agent tools; repeat as needed. The legacy gh value "
            "is equivalent to --gh. Agent setups "
            "require an explicit coding provider"
        ),
    )
    parser.add_argument(
        "--no-agent-tool",
        dest="no_agent_tools",
        action=CommaSeparatedChoicesAction,
        allowed_values=AGENT_TOOLS,
        metavar="TOOL",
        help="Disable one or more default or saved agent tools",
    )
    browser_automation_group = parser.add_mutually_exclusive_group()
    browser_automation_group.add_argument(
        "--browser-automation",
        choices=BROWSER_AUTOMATION_PROVIDERS,
        metavar="PROVIDER",
        help="Install and register browser automation for selected compatible agents",
    )
    browser_automation_group.add_argument(
        "--no-browser-automation",
        dest="disable_browser_automation",
        action="store_true",
        help="Disable profile-provided browser automation",
    )


def _add_web_interface_arguments(parser: argparse.ArgumentParser, *, for_remote: bool) -> None:
    """Agent web interfaces, web ports and device pairing."""
    parser.add_argument(
        "--t3code-ready",
        dest="t3code_ready",
        action="store_true",
        default=False,
        help=(
            "Enable headless T3 Code with GitHub CLI. Defaults to read-write Git "
            "unless --git-access is set. Requires an explicit coding provider"
        ),
    )
    web_interface_group = parser.add_mutually_exclusive_group()
    web_interface_group.add_argument(
        "--t3code-desktop",
        action="store_true",
        help="Install or integrate the upstream-listed t3code-bin AUR desktop package (agent_cachyos only); replaces the managed T3 web service",
    )
    web_interface_group.add_argument(
        "--web-interface",
        dest="web_interfaces",
        action="append",
        choices=WEB_INTERFACES,
        metavar="INTERFACE",
        help=(
            "Install an explicit headless web interface; repeat as needed "
            "(currently: t3code)"
        ),
    )
    web_interface_group.add_argument(
        "--no-web-interface",
        dest="disable_web_interface",
        action="store_true",
        help="Disable profile-provided web interfaces",
    )
    parser.add_argument(
        "--web-interface-host",
        dest="web_interface_host",
        metavar="IP",
        help=(
            "Bind address for web interfaces (default: loopback; a non-loopback "
            "address requires --web-interface-lan, --access-source or --web-interface-source)"
        ),
    )
    parser.add_argument(
        "--web-interface-port",
        dest="web_interface_port",
        type=int,
        metavar="PORT",
        help="TCP port for web interfaces (default: 3773)",
    )
    parser.add_argument(
        "--web-interface-lan",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Allow the VM's private LAN to reach T3 Code and its pairing portal. "
            "Infer IPv4 /24 and IPv6 ULA /64 or use configured static prefixes. "
            "Keeps the default HTTP listeners on loopback."
        ),
    )
    web_source_group = parser.add_mutually_exclusive_group()
    web_source_group.add_argument(
        "--web-interface-source",
        dest="web_interface_sources",
        action="append",
        metavar="IP_OR_CIDR",
        help=(
            "Allow a LAN client IP or subnet on the managed T3 HTTPS gateway, including on lite VMs, "
            "and any explicitly selected direct web listener. Repeat as needed."
        ),
    )
    web_source_group.add_argument(
        "--no-web-interface-source",
        dest="clear_web_interface_sources",
        action="store_true",
        help="Clear explicit web-interface sources while keeping any LAN or general grants",
    )
    parser.add_argument(
        "--web-port",
        dest="web_ports",
        action="append",
        type=int,
        metavar="PORT",
        help=(
            "Allow an additional global TCP web port through UFW; repeat as "
            "needed"
        ),
    )
    parser.add_argument(
        "--default-web-ports",
        action=argparse.BooleanOptionalAction,
        default=False if for_remote else None,
        help="Allow TCP 80, 443, 8080 and 8081 on full agent VMs (opt-in)",
    )
    device_pairing_group = parser.add_mutually_exclusive_group()
    device_pairing_group.add_argument(
        "--device-pairing",
        dest="device_pairing_providers",
        action="append",
        choices=DEVICE_PAIRING_PROVIDERS,
        metavar="PROVIDER",
        help=(
            "Install the optional standalone device-pairing portal; repeat "
            "for future providers (currently: t3code)"
        ),
    )
    parser.add_argument(
        "--device-pairing-port",
        type=int,
        default=3774 if for_remote else None,
        metavar="PORT",
        help="TCP port for the protected device-pairing portal (default: 3774)",
    )
    parser.add_argument(
        "--device-pairing-payload",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    device_pairing_group.add_argument(
        "--no-device-pairing",
        dest="disable_device_pairing",
        action="store_true",
        help=(
            "Remove the managed device-pairing portal and its Basic Auth "
            "credentials from a saved host"
        ),
    )
    if not for_remote:
        parser.add_argument(
            "--device-pairing-auth-file",
            metavar="PATH",
            help=(
                "Controller-local Nginx htpasswd file used to protect the "
                "device-pairing portal"
            ),
        )
        parser.add_argument(
            "--device-pairing-password",
            dest="device_pairing_auth_password",
            metavar="PASSWORD",
            help=(
                "Controller-local portal password; hashed before staging and not "
                "saved. The username defaults to the setup username. When pairing "
                "is enabled, omit this option for a hidden prompt or use "
                "--device-pairing-auth-file; a command-line value may appear in "
                "shell history and process arguments"
            ),
        )


def _add_panel_arguments(parser: argparse.ArgumentParser, *, for_remote: bool) -> None:
    """Web panel, approvals and maintenance agent."""
    web_panel_group = parser.add_mutually_exclusive_group()
    from lib.maintenance_agent_config import add_policy_arguments

    add_policy_arguments(parser)
    broker_group = parser.add_mutually_exclusive_group()
    from lib.privilege_setup import DEFAULT_PRIVILEGE_BROKER_PORT
    broker_group.add_argument("--approval-panel", dest="privilege_broker", nargs="?", const=DEFAULT_PRIVILEGE_BROKER_PORT,
                              type=_approval_panel_port, metavar="PORT",
                              help="Install a standalone HTTPS approval panel (default port 9444). "
                                   "Combine with --web-panel for two logins to the same request queue")
    broker_group.add_argument("--privilege-broker", dest="privilege_broker", action="store_const", const=0,
                              help="Enable approvals with the web panel login (the default). On agent VMs, "
                                   "remove the standalone panel unless a standalone password flag selects it")
    broker_group.add_argument("--no-privilege-broker", dest="disable_privilege_broker", action="store_true",
                              help="Disable privileged requests and remove the approval listener; retain audit history")
    broker_group.add_argument("--no-approval-panel", dest="disable_approval_panel", action="store_true",
                              help="Remove the standalone approval listener and password; retain approvals in the main web panel")
    if for_remote:
        parser.add_argument("--privilege-broker-auth", help=argparse.SUPPRESS)
        parser.add_argument("--privilege-broker-host", help=argparse.SUPPRESS)
    else:
        parser.add_argument("--approval-panel-password", "--privilege-broker-password", dest="privilege_broker_password", nargs="?", const="", metavar="PASSWORD",
                            help=(
                                "Both names enable the standalone approval panel, even with "
                                "--privilege-broker. Set its own password or omit the value to "
                                "prompt securely. Keep --approval-panel and omit the password "
                                "flag to reuse the installed password. A command-line value may "
                                "appear in shell history and process arguments"
                            ))
    web_panel_group.add_argument(
        "--web-panel",
        dest="web_panel_port",
        nargs="?",
        const=WEB_PANEL_DEFAULT_PORT_SENTINEL,
        type=int,
        metavar="PORT",
        help=(
            "Install the authenticated Basaltwater web panel; the optional "
            "port defaults to 80, or 443 with --ssl"
        ),
    )
    web_panel_group.add_argument(
        "--no-web-panel",
        dest="disable_web_panel",
        action="store_true",
        help="Remove the managed web panel and its Basic Auth credentials",
    )
    parser.add_argument(
        "--guacamole",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Install an embedded browser desktop in the HTTPS web panel; enables a shared desktop without opening RDP ingress. --no-guacamole removes browser access",
    )
    parser.add_argument(
        "--web-panel-payload",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    _add_toggle(
        parser, "--web-panel-notification-ingest", for_remote=for_remote,
        help=(
            "Enable the HTTPS bearer-token notification ingest endpoint at "
            "/api/v1/notifications"
        ),
    )
    if not for_remote:
        parser.add_argument(
            "--web-panel-password",
            dest="web_panel_auth_password",
            nargs="?",
            const=True,
            metavar="PASSWORD",
            help=(
                "Set the web panel password, including for /approvals. "
                "Omit the value to prompt securely. "
                "The password is hashed before staging. A command-line value "
                "may appear in shell history and process arguments"
            ),
        )


def _add_kiosk_arguments(parser: argparse.ArgumentParser) -> None:
    """Local browser kiosk on a Proxmox host."""
    kiosk_group = parser.add_mutually_exclusive_group()
    kiosk_group.add_argument(
        "--kiosk", dest="kiosk_mode", choices=("cli", "web"), default=None,
        help="Install the Proxmox local browser kiosk; web starts it at boot, cli keeps boot in the console",
    )
    kiosk_group.add_argument(
        "--no-kiosk", dest="kiosk_mode", action="store_const", const="off",
        help="Remove only managed Proxmox kiosk configuration",
    )
    parser.add_argument(
        "--kiosk-url", metavar="URL",
        help="HTTP or HTTPS homepage for an enabled Proxmox kiosk (defaults are resolved on the target)",
    )
    kiosk_destinations_group = parser.add_mutually_exclusive_group()
    kiosk_destinations_group.add_argument(
        "--kiosk-destination", dest="kiosk_destinations", action="append",
        type=parse_kiosk_destination, metavar="NAME=URL", default=None,
        help="Named HTTP(S) link on the Proxmox kiosk homepage; repeat up to 16 times to replace the saved list",
    )
    kiosk_destinations_group.add_argument(
        "--clear-kiosk-destinations", dest="kiosk_destinations",
        action="store_const", const=[],
        help="Clear saved Proxmox kiosk links and return to the direct homepage",
    )


def _add_git_arguments(parser: argparse.ArgumentParser, *, for_remote: bool) -> None:
    """Git access, identity and staged credentials."""
    parser.add_argument(
        "--git-access",
        choices=GIT_ACCESS_POLICIES,
        default=None if not for_remote else "none",
        help="Target VM Git policy (none, read, or read-write)",
    )
    parser.add_argument(
        "--git-host",
        default="github.com",
        metavar="HOST",
        help="GitHub CLI credential host (currently github.com only)",
    )
    parser.add_argument(
        "--git-credential",
        dest="git_credentials",
        action="append",
        nargs=2,
        metavar=("HTTPS_ORIGIN", "USERNAME"),
        help=(
            "Configure one origin-scoped HTTPS Git/LFS credential using the "
            "matching workspace password; repeat for additional origins"
        ),
    )
    if for_remote:
        from lib.credentials import parse_resolved_credential

        parser.add_argument(
            "--resolved-credential", dest="resolved_credentials",
            action="append", type=parse_resolved_credential, help=argparse.SUPPRESS,
        )
    parser.add_argument("--git-name", dest="git_author_name", metavar="NAME",
                        help="Set the target user's global Git commit name; saved per VM")
    parser.add_argument("--git-email", dest="git_author_email", metavar="EMAIL",
                        help="Set the target user's global Git commit email; saved per VM")
    parser.add_argument("--git-identity", dest="git_identity_source", choices=("active", "none"),
                        help="Fill missing Git identity from the controller (default: active); none disables automatic identity setup")
    if not for_remote:
        parser.add_argument(
            "--git-ca-certificate",
            dest="git_ca_certificates",
            action="append",
            nargs=2,
            metavar=("HTTPS_ORIGIN", "SOURCE"),
            help=(
                "Trust a local PATH or authenticated ssh://USERNAME@HOST/PATH "
                "PEM certificate bundle only for one Git HTTPS origin; repeatable"
            ),
        )
    parser.add_argument(
        "--git-ca-pem",
        dest="git_ca_pems",
        action="append",
        nargs=2,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--no-git-credentials",
        dest="clear_git_credentials",
        action="store_true",
        help=(
            "Remove all Basaltwater-managed HTTPS Git credentials and private "
            "CA settings from the target user"
        ),
    )
    parser.add_argument(
        "--agent-payload",
        dest="agent_payload",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--github-auth-payload",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--git-identity-payload",
        action="store_true",
        help=argparse.SUPPRESS,
    )


def _add_agent_auth_arguments(parser: argparse.ArgumentParser, *, for_remote: bool) -> None:
    """Sign-in for the Git and agent tools."""
    if not for_remote:
        git_auth_group = parser.add_mutually_exclusive_group()
        git_auth_group.add_argument(
            "--git-auth",
            dest="git_auth_source",
            choices=("none",),
            help="Clear any saved GitHub credential selection without changing the target login",
        )
        git_auth_group.add_argument(
            "--git-auth-file",
            dest="git_auth_file",
            metavar="PATH",
            help="Seed missing GitHub CLI credentials from a controller-local file",
        )
        git_auth_group.add_argument(
            "--git-auth-token",
            dest="git_auth_token",
            metavar="TOKEN",
            help=(
                "Seed missing GitHub CLI credentials with a classic or fine-grained "
                "token; prefer --git-auth-credential or --git-auth-file to keep "
                "secrets out of shell history and process arguments"
            ),
        )
        git_auth_group.add_argument(
            "--git-auth-credential",
            dest="git_auth_credential",
            metavar="NAME",
            help=(
                "Seed missing GitHub CLI credentials with a token from the "
                "named workspace credential; save only the name for reruns"
            ),
        )
        parser.add_argument(
            "--agent-auth",
            dest="agent_auth_source",
            choices=("login", "none"),
            help=(
                "Authorize Codex on the target with a ChatGPT device code (login), "
                "or disable profile defaults (none); agent VM profiles default to login"
            ),
        )
        parser.add_argument(
            "--agent-auth-file",
            dest="agent_auth_files",
            action="append",
            nargs=2,
            metavar=("TOOL", "PATH"),
            help=(
                "Stage one selected agent credential file, preserving existing "
                "auth except for safe stale-Codex refresh; repeat for different "
                "tools"
            ),
        )
        parser.add_argument(
            "--agent-config",
            dest="agent_config_source",
            choices=("active",),
            help="Copy optional non-secret agent config from the active controller user",
        )
        parser.add_argument(
            "--interactive",
            action="store_true",
            help="Choose tools, repositories, access, and credential sources interactively",
        )
    if for_remote:
        parser.add_argument("--agent-auth-mode", dest="agent_auth_source",
                            choices=("login", "check", "none"), default="none",
                            help=argparse.SUPPRESS)


def _add_repository_arguments(parser: argparse.ArgumentParser, *, for_remote: bool) -> None:
    """Repositories cloned for the agent."""
    parser.add_argument("--repo", dest="agent_repos",
                       action="append",
                       metavar="GIT_URL",
                       help="Clone an HTTPS repository on the target VM; repeat as needed")
    _add_toggle(
        parser, "--git-lfs", for_remote=for_remote, dest="install_git_lfs",
        help="Install Git LFS and initialize it for the target user before repository clones",
    )
    parser.add_argument(
        "--agent-workspace",
        metavar="PATH",
        help=(
            "Directory in which agent repositories are cloned; defaults to "
            "the target user's ~/repos"
        ),
    )


def _add_deployment_arguments(parser: argparse.ArgumentParser, *, for_remote: bool) -> None:
    """Deployed applications, TLS and Cloudflare."""
    parser.add_argument("--deploy", dest="deploy_specs",
                       action=DeploySpecAction, nargs="+", metavar="DEPLOY",
                       help="Deploy git repositories as DOMAIN_OR_PATH GIT_URL pairs (can be used multiple times)")
    parser.add_argument(
        "--deploy-antistatic-admin", action="append", nargs=2, metavar=("DOMAIN", "USERNAME"),
        help="Enable Antistatic report administration for this deployment domain. "
             "Use an empty username to remove managed admin credentials.",
    )

    if not for_remote:
        build_selection = parser.add_mutually_exclusive_group()
        build_selection.add_argument(
            "--build-on",
            dest="build_on",
            metavar="SAVED-BUILDER",
            help="Select a saved builder for artifact deployments; generate initial target grants from --deploy",
        )
        build_selection.add_argument(
            "--no-build-on",
            dest="clear_build_on",
            action="store_true",
            help="Clear the saved builder selection and return to target builds",
        )
    parser.add_argument(
        "--artifact-deployments",
        action="store_true",
        help=argparse.SUPPRESS,
    )

    deployment_mode_group = parser.add_mutually_exclusive_group()
    deployment_mode_group.add_argument("--deployment-lite", dest="deployment_mode", action="store_const", const="lite",
                                       help="Use uploaded repository files only (skip if not available)")
    deployment_mode_group.add_argument("--deployment-full", dest="deployment_mode", action="store_const", const="full",
                                       help="Upload a fresh repository copy and rebuild everything (force redeploy)")

    parser.add_argument("--full-deploy", dest="full_deploy", action="store_true",
                       help="Always rebuild deployments even if they haven't changed (default: skip unchanged deployments)")
    parser.add_argument("--deploy-latest", action=DeployLatestSpecAction, nargs=2,
                        metavar=("DOMAIN_OR_PATH", "GIT_URL"),
                        help="Deploy latest packages and releases (bypassing age policy); requires DOMAIN_OR_PATH and GIT_URL")
    _add_toggle(
        parser, "--ssl", for_remote=for_remote, dest="enable_ssl",
        help="Enable SSL/TLS: Let's Encrypt for deployed domains and a self-signed certificate for hostless Gogs",
    )
    parser.add_argument("--ssl-email", dest="ssl_email",
                       help="Email address for Let's Encrypt registration (optional)")
    _add_toggle(
        parser, "--cloudflare", for_remote=for_remote, dest="enable_cloudflare",
        help="Configure Cloudflare Tunnel; close unrestricted HTTP/HTTPS after activation, retaining --lan-access / --access-source access",
    )
    parser.add_argument(
        "--cloudflare-allow-direct",
        action=argparse.BooleanOptionalAction,
        default=False if for_remote else None,
        help=(
            "With --cloudflare, also allow unrestricted direct HTTP/HTTPS on TCP 80/443. "
            "Otherwise only --lan-access / --access-source networks retain direct access"
        ),
    )


def _add_webhook_arguments(parser: argparse.ArgumentParser, *, for_remote: bool) -> None:
    """Builds started by signed GitHub webhooks."""
    _add_toggle(
        parser, "--webhook-builds", for_remote=for_remote, dest="enable_webhook_builds",
        help="Accept signed GitHub push webhooks into the managed build worker; requires --build-server",
    )
    parser.add_argument("--webhook-repository", dest="webhook_repositories", action="append", metavar="OWNER/REPO",
                        help="Repository allowed to submit signed webhook builds; repeat as needed")
    parser.add_argument("--webhook-branch", dest="webhook_branches", action="append", metavar="BRANCH",
                        help="Allowed push branch for webhook repositories (default: main); repeat as needed")
    parser.add_argument("--webhook-domain", metavar="DOMAIN",
                        help="Public HTTPS hostname for /basaltwater-builds/github; requires --ssl")
    parser.add_argument("--webhook-secret", metavar="SECRET",
                        help="Set or rotate the webhook signing secret; transient, or generated on the builder when omitted")
    parser.add_argument("--webhook-github-token", metavar="TOKEN",
                        help="Read-only GitHub token for private webhook repositories; retained only by the builder's source broker")


def _add_github_runner_arguments(parser: argparse.ArgumentParser, *, for_remote: bool) -> None:
    """Self-hosted GitHub Actions runner."""
    parser.add_argument("--github-runner", dest="enable_github_runner", action=argparse.BooleanOptionalAction,
                        default=None, help="Add a GitHub Actions runner with shared host build capacity")

    runner_scope = parser.add_mutually_exclusive_group()
    runner_scope.add_argument("--ci-repository", action="append", metavar="OWNER/REPO",
                       help="Private github.com repository; repeat for multiple repositories sharing one job slot")
    runner_scope.add_argument("--ci-organization", metavar="ORGANIZATION",
                             help="GitHub organization for --github-runner; private repositories only")
    parser.add_argument("--ci-runner-group", metavar="GROUP",
                        help="GitHub runner group for organization scope (default: organization's default group)")
    parser.add_argument("--ci-allowed-user", dest="ci_allowed_users", action="append", metavar="LOGIN",
                       help="Trusted GitHub identity allowed by the runner job gate; repeat for each user")
    parser.add_argument("--ci-label", dest="ci_labels", action="append", metavar="LABEL",
                       help="Additional GitHub runner label; repeat as needed")
    if for_remote:
        parser.add_argument("--ci-registration-payload", action="store_true", help=argparse.SUPPRESS)
    else:
        runner_auth = parser.add_mutually_exclusive_group()
        runner_auth.add_argument("--ci-registration-token", metavar="TOKEN",
                                 help="One-hour runner registration token; transient and never saved")
        runner_auth.add_argument("--ci-registration-token-file", metavar="PATH",
                                 help="Private file containing a one-hour runner registration token")
        runner_auth.add_argument("--ci-register-with-gh", action="store_true",
                                 help="Request a runner registration token using the controller's GitHub CLI login")


def _add_build_arguments(parser: argparse.ArgumentParser, *, for_remote: bool) -> None:
    """Managed build host and build target roles."""
    parser.add_argument("--build-server", dest="is_build_server",
                       action=argparse.BooleanOptionalAction if not for_remote else "store_true",
                       default=None,
                       help="Install a managed builder for arbitrary authenticated projects; no project enrollment flags required")
    if for_remote:
        parser.add_argument(
            "--disable-build-host",
            action="store_true",
            help=argparse.SUPPRESS,
        )
        parser.add_argument(
            "--disable-build-target",
            action="store_true",
            help=argparse.SUPPRESS,
        )
        parser.add_argument(
            "--build-host-enrollment-json",
            help=argparse.SUPPRESS,
        )
    else:
        build_host_policy = parser.add_mutually_exclusive_group()
        build_host_policy.add_argument(
            "--build-host-policy",
            metavar="FILE",
            help="Load the public build host enrollment policy from FILE",
        )
        build_host_policy.add_argument(
            "--build-host-enrollment-json",
            help=argparse.SUPPRESS,
        )
        build_host_policy.add_argument(
            "--build-project", action="append", nargs=2,
            metavar=("DOMAIN[/PATH]", "HTTPS_URL"),
            help="Generate managed builder grants for this destination and repository; repeat for each project",
        )
        parser.add_argument(
            "--build-limit", action="append", nargs=2, metavar=("RESOURCE", "INTEGER"),
            help="Override a generated build policy resource ceiling (for example memory_bytes 1073741824); repeat as needed",
        )
        parser.add_argument(
            "--build-max-records", type=int, metavar="N",
            help="Record limit for generated builder or target enrollment (default: 128)",
        )
        parser.add_argument(
            "--build-max-bytes", type=int, metavar="BYTES",
            help="Storage limit for generated enrollment (default: builder 64 GiB, target 8 GiB)",
        )
    if for_remote:
        parser.add_argument(
            "--build-target-enrollment-json",
            help=argparse.SUPPRESS,
        )
    else:
        build_target_policy = parser.add_mutually_exclusive_group()
        build_target_policy.add_argument(
            "--build-target-policy",
            metavar="FILE",
            help="Load the public typed target enrollment policy from FILE",
        )
        build_target_policy.add_argument(
            "--build-target-enrollment-json",
            help=argparse.SUPPRESS,
        )
        build_target_policy.add_argument(
            "--build-target-auto", action="store_true",
            help="Generate or update target grants from the complete deployment set; automatic for an initial --build-on setup",
        )
        parser.add_argument(
            "--no-build-target",
            dest="disable_build_target",
            action="store_true",
            help="Remove managed typed target authority while preserving applications and their data",
        )


def _add_samba_arguments(parser: argparse.ArgumentParser, *, for_remote: bool) -> None:
    """Samba shares and SMB mounts."""
    _add_toggle(
        parser, "--samba", for_remote=for_remote, dest="enable_samba",
        help="Install and configure Samba for SMB file sharing",
    )
    samba_source_group = parser.add_mutually_exclusive_group()
    samba_source_group.add_argument(
        "--samba-source",
        dest="samba_sources",
        action="append",
        metavar="IP_OR_CIDR",
        help=(
            "Allow Samba only from this IP or CIDR in addition to generic "
            "access sources; repeat as needed"
        ),
    )
    samba_source_group.add_argument(
        "--no-samba-source",
        dest="clear_samba_sources",
        action="store_true",
        help="Clear saved Samba-specific access sources",
    )
    samba_cache_group = parser.add_mutually_exclusive_group()
    samba_cache_group.add_argument(
        "--samba-metadata-cache",
        dest="samba_metadata_cache",
        metavar="PATH",
        help=(
            "Store Samba's disposable TDB metadata cache in this absolute "
            "directory (for example, on SSD storage)"
        ),
    )
    samba_cache_group.add_argument(
        "--no-samba-metadata-cache",
        dest="clear_samba_metadata_cache",
        action="store_true",
        help="Clear a saved custom Samba metadata-cache directory",
    )
    parser.add_argument(
        "--share",
        dest="samba_shares",
        action="append",
        nargs=4,
        metavar=("ACCESS_TYPE", "SHARE_NAME", "PATH", "USERS"),
        help=(
            "Configure a Samba share: access_type (read|write), share_name, "
            "absolute path, and comma-separated usernames or username:password "
            "pairs. Prefer saved workspace credentials; inline passwords may "
            "appear in shell history and process arguments. Repeat as needed"
        ),
    )
    parser.add_argument("--credential", dest="share_credentials",
                        action="append", nargs=2, metavar=("USERNAME", "PASSWORD"),
                        help=(
                            "Supply a password for exactly one declared consumer of USERNAME. "
                            "Passing PASSWORD may expose it in shell history and process "
                            "arguments. Use basaltw credentials set with a service and "
                            "destination for hidden entry. Repeat as needed"
                        ))

    _add_toggle(
        parser, "--smbclient", for_remote=for_remote, dest="enable_smbclient",
        help="Install SMB/CIFS client packages for connecting to network shares (default: enabled for pc_dev)",
    )

    parser.add_argument(
        "--mount-smb",
        dest="smb_mounts",
        action="append",
        nargs=5,
        metavar=("MOUNTPOINT", "IP", "CREDENTIALS", "SHARE", "SUBDIR"),
        help=(
            "Mount an SMB share; CREDENTIALS may be a username with a saved "
            "workspace credential or username:password. Prefer saved credentials; "
            "inline passwords may "
            "appear in shell history and process arguments. This also enables "
            "--smbclient. Repeat as needed"
        ),
    )


def _add_syncthing_arguments(parser: argparse.ArgumentParser, *, for_remote: bool) -> None:
    """Managed Syncthing endpoint."""
    syncthing_group = parser.add_mutually_exclusive_group()
    syncthing_group.add_argument(
        "--syncthing",
        dest="enable_syncthing",
        action="store_true",
        default=False if for_remote else None,
        help=(
            "Install a managed Syncthing endpoint with an authenticated HTTPS "
            "admin UI"
        ),
    )
    syncthing_group.add_argument(
        "--no-syncthing",
        dest="disable_syncthing",
        action="store_true",
        help=(
            "Stop and remove the managed Syncthing service while preserving "
            "its identity, database, and synchronized files"
        ),
    )
    parser.add_argument(
        "--syncthing-admin",
        dest="syncthing_admin",
        default=None,
        metavar="USERNAME",
        help=(
            "Workspace credential username for the Syncthing web administrator "
            "(default: syncthing-admin)"
        ),
    )
    parser.add_argument(
        "--syncthing-root",
        dest="syncthing_root",
        default=None,
        metavar="PATH",
        help=(
            "Confine Syncthing folders to this storage root "
            "(default: /srv/syncthing)"
        ),
    )


def _add_storage_job_arguments(parser: argparse.ArgumentParser) -> None:
    """Scheduled sync, backup and scrub jobs."""
    parser.add_argument("--sync", dest="sync_specs",
                       action="append", nargs=3, metavar=("SOURCE", "DESTINATION", "INTERVAL"),
                       help="Configure directory synchronization: source_path, destination_path, interval (hourly|daily|weekly|biweekly|monthly|bimonthly). Uses rsync with systemd timer (can be used multiple times)")

    parser.add_argument(
        "--backup",
        dest="backup_specs",
        action="append",
        nargs="+",
        metavar="BACKUP",
        help=(
            "Copy a directory on a schedule: SOURCE DESTINATION INTERVAL "
            "[keep=N] [git=include]; keep=N adds dated restore points instead "
            "of maintaining one mirror; repeat as needed"
        ),
    )

    parser.add_argument("--scrub", dest="scrub_specs",
                       action="append", nargs=4, metavar=("DIRECTORY", "DATABASE_PATH", "REDUNDANCY", "FREQUENCY"),
                       help="Configure data integrity checking: /path/to/directory, relative/or/absolute/path/to/.pardatabase, redundancy%%, frequency (hourly|daily|weekly|biweekly|monthly|bimonthly). Uses par2 with systemd timer (can be used multiple times)")


def _add_notification_arguments(parser: argparse.ArgumentParser) -> None:
    """Notification targets and delivery policy."""
    parser.add_argument("--notify", dest="notify_specs",
                       action="append", nargs=2, metavar=("TYPE", "TARGET"),
                       help=("Repeat for each webhook URL or mailbox address. Use --notify webhook - for hidden entry. "
                             "Use --notify lan-panel - to enroll a private-IP panel CA on first use."))
    parser.add_argument(
        "--notification-level",
        choices=NOTIFICATION_LEVELS,
        help=(
            "Set outbound notification volume: verbose sends every produced event; "
            "normal keeps each job's default; warning or error applies a severity "
            "threshold while retaining recovery events; off disables delivery"
        ),
    )
    parser.add_argument(
        "--notification-strict-https",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Require system or configured CA verification for HTTPS webhooks; by default, valid self-signed certificates are trusted with sanity checks and warnings",
    )
    parser.add_argument(
        "--notification-allow-unverified-https",
        dest="notification_strict_https",
        action="store_false",
        default=None,
        help="Disable HTTPS certificate and hostname verification for notification webhooks",
    )
    parser.add_argument(
        "--notification-ca-file",
        metavar="PATH",
        help="Enable webhook HTTPS verification with an additional sender-local PEM CA bundle; use an empty value to clear",
    )


def _add_service_arguments(parser: argparse.ArgumentParser) -> None:
    """Antistatic, Gogs and HomeBox services."""
    parser.add_argument("--antistatic-server", dest="antistatic_server",
                        metavar="[DOMAIN][:PORT]",
                        help="Deploy the antistatic lobby server behind nginx. "
                            "DOMAIN is the optional public hostname; PORT is the internal listen port "
                            f"(default: 8080). Hostless specs like :8080 listen directly without nginx. "
                             "The built-in STUN responder uses direct public UDP 3478 even when Cloudflare tunnel "
                             "support is enabled.")

    antistatic_admin_group = parser.add_mutually_exclusive_group()
    antistatic_admin_group.add_argument(
        "--antistatic-admin",
        dest="antistatic_admin",
        metavar="USERNAME",
        help="Enable the HTTPS-only antistatic-server admin interface. Resolve the password "
             "from --credential USERNAME PASSWORD or a workspace credential scoped to this target.",
    )
    antistatic_admin_group.add_argument(
        "--no-antistatic-admin",
        dest="antistatic_admin",
        action="store_const",
        const="",
        help="Disable the antistatic-server admin interface and remove its remote credentials.",
    )

    parser.add_argument("--antistatic-db", dest="antistatic_db",
                       metavar="[DOMAIN][:PORT]",
                       help="Deploy the antistatic-db service behind nginx. "
                            "DOMAIN is the optional public hostname; PORT is the internal listen port "
                            "(default: 8081). Hostless specs like :8081 listen directly without nginx.")

    parser.add_argument(
        "--gogs",
        dest="gogs",
        nargs="+",
        metavar="GOGS",
        help="Deploy Gogs as a minimal self-hosted Git service. "
             "Usage: --gogs DOMAIN[:PORT] [DATA_PATH]. DOMAIN is the optional public "
             "hostname, PORT is the direct public HTTP/HTTPS port and defaults to "
             "3000 (with --cloudflare it remains the private backend port), and "
             "DATA_PATH defaults to /var/lib/gogs. "
             "Hostless specs bind to loopback unless --gogs-source is repeated.",
    )
    parser.add_argument(
        "--gogs-source",
        dest="gogs_sources",
        action="append",
        metavar="IP_OR_CIDR",
        help=(
            "Allow a trusted private IPv4 source to reach a hostless Gogs port; "
            "repeat as needed"
        ),
    )

    homebox_group = parser.add_mutually_exclusive_group()
    homebox_group.add_argument("--homebox", nargs="+", metavar="HOMEBOX",
                              help="Install native HomeBox: DOMAIN[:PORT] [DATA_PATH]; hostname requires --ssl, :PORT is loopback-only")
    homebox_group.add_argument("--no-homebox", dest="homebox", action="store_const", const=[],
                              help="Remove the managed HomeBox unit and proxy, preserving inventory, secrets, and releases")
    parser.add_argument("--homebox-version", metavar="TAG",
                        help="Explicit stable HomeBox version (new installs default to latest stable; reruns retain the installed version)")
    parser.add_argument("--homebox-admin", metavar="EMAIL", help="Initial HomeBox account email (default: admin@homebox.local); password generated on target")
    parser.add_argument("--homebox-port", type=int, metavar="PORT", help="Loopback backend port for hostname-based HomeBox (default: 7745)")


def _add_restart_arguments(parser: argparse.ArgumentParser, *, for_remote: bool) -> None:
    """Automatic restarts after updates."""
    restart_group = parser.add_mutually_exclusive_group()
    restart_group.add_argument("--auto-restart", dest="auto_restart",
                               action="store_true",
                               default=False if for_remote else None,
                               help="Allow automatic restarts after updates when no users are active.")
    restart_group.add_argument("--no-auto-restart", dest="auto_restart",
                               action="store_false",
                               help="Disable normal automatic restarts after updates.")
    parser.add_argument(
        "--no-restart", nargs=0, action=RemovedSetupOptionAction, const="use --no-auto-restart",
        default=argparse.SUPPRESS, help=argparse.SUPPRESS,
    )
    parser.add_argument("--auto-restart-force-days", dest="auto_restart_force_days",
                        type=int,
                        default=None,
                        help="Force restart after this many days of deferral. Use 0 to never force.")
    parser.add_argument("--auto-restart-grace", dest="auto_restart_grace",
                        type=int,
                        default=None,
                        help="Minutes of warning before an automatic restart starts.")


def add_setup_arguments(
    parser: argparse.ArgumentParser,
    for_remote: bool = False,
    allow_steps: bool = False,
    include_system_type: bool = False,
    include_host: bool = True,
) -> None:
    """Add the shared setup/patch argument surface to an argparse parser."""

    from lib.headscale.config import add_headscale_arguments

    add_headscale_arguments(parser, for_remote=for_remote)
    if not for_remote:
        _add_target_arguments(parser, include_system_type=include_system_type, include_host=include_host)
    _add_account_arguments(parser, for_remote=for_remote)
    _add_network_arguments(parser)
    _add_machine_arguments(parser)
    _add_access_arguments(parser)
    _add_storage_arguments(parser, for_remote=for_remote)
    _add_swap_arguments(parser)
    _add_label_arguments(parser, for_remote=for_remote)
    if not for_remote:
        _add_provisioning_arguments(parser)
    if for_remote:
        _add_remote_identity_arguments(parser)
    if allow_steps or for_remote:
        parser.add_argument("--steps", dest="custom_steps",
                           help="Space-separated list of steps to run (e.g., 'install_node install_python')")
    _add_desktop_arguments(parser, for_remote=for_remote)
    _add_package_arguments(parser, for_remote=for_remote)
    _add_software_arguments(parser, for_remote=for_remote)
    _add_publishing_arguments(parser)
    _add_live_check_arguments(parser)
    _add_agent_tool_arguments(parser, for_remote=for_remote)
    _add_web_interface_arguments(parser, for_remote=for_remote)
    _add_panel_arguments(parser, for_remote=for_remote)
    _add_kiosk_arguments(parser)
    _add_git_arguments(parser, for_remote=for_remote)
    _add_agent_auth_arguments(parser, for_remote=for_remote)
    _add_repository_arguments(parser, for_remote=for_remote)
    _add_deployment_arguments(parser, for_remote=for_remote)
    _add_webhook_arguments(parser, for_remote=for_remote)
    _add_github_runner_arguments(parser, for_remote=for_remote)
    _add_build_arguments(parser, for_remote=for_remote)
    _add_samba_arguments(parser, for_remote=for_remote)
    _add_syncthing_arguments(parser, for_remote=for_remote)
    _add_storage_job_arguments(parser)
    _add_notification_arguments(parser)
    _add_service_arguments(parser)
    _add_restart_arguments(parser, for_remote=for_remote)
    parser.add_argument("--dry-run", action="store_true",
                       help="Show what would be done without executing commands")


def create_setup_argument_parser(
    description: str,
    for_remote: bool = False,
    allow_steps: bool = False
) -> argparse.ArgumentParser:
    from lib.cli_parser import FastArgumentParser

    parser = FastArgumentParser(description=description)
    add_setup_arguments(parser, for_remote=for_remote, allow_steps=allow_steps)
    return parser
