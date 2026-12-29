"""Live, end-to-end Proxmox guest test.

This test provisions a real Proxmox guest, exercises the management helpers in
``lib/proxmox/manage.py`` against it (status, list, start, stop, health), and
then destroys it. The VM path is the primary workflow; LXC remains available as
an explicit compatibility mode. The test is gated behind the ``live_proxmox``
expensive-test category so it never runs in the default suite.

To run it manually::

    # VM-first path (recommended)
    BASALTWATER_RUN_LIVE_PROXMOX=1 \
    PROXMOX_TEST_HOST=10.0.0.10 \
    PROXMOX_TEST_GUEST_TYPE=vm \
    PROXMOX_TEST_USER=root \
    PROXMOX_TEST_SSH_KEY=~/.ssh/proxmox_ed25519 \
    PROXMOX_TEST_IP=10.0.0.50/24 \
    PROXMOX_TEST_STORAGE=local-lvm \
    python3 -m unittest tests.test_proxmox_live

    # Optional for VM runs, select a catalog release (default debian)
    PROXMOX_TEST_BASE=debian-12

    # Override the catalog with a pre-uploaded qcow2
    PROXMOX_TEST_IMAGE=local:import/debian-13-genericcloud-amd64.qcow2

    # Or use an HTTPS URL with a trusted SHA-512 digest
    PROXMOX_TEST_IMAGE="$image_url" PROXMOX_TEST_IMAGE_SHA512="$expected_sha512"

    # LXC compatibility path
    BASALTWATER_RUN_LIVE_PROXMOX=1 \
    PROXMOX_TEST_HOST=10.0.0.10 \
    PROXMOX_TEST_GUEST_TYPE=lxc \
    PROXMOX_TEST_TEMPLATE=local:vztmpl/debian-13-standard_13.1-2_amd64.tar.zst \
    PROXMOX_TEST_STORAGE=local-lvm \
    PROXMOX_TEST_BRIDGE=vmbr0 \
    PROXMOX_TEST_VMID=9999 \
    python3 -m unittest tests.test_proxmox_live

    # or via the runner:
    ./run_tests.py --expensive live_proxmox tests.test_proxmox_live

The VM address must be reserved for the test and include its prefix length.
Pin the node in the active workspace first. Set ``PROXMOX_TEST_GUEST_KEY``
to a separate guest identity with a matching .pub file. Otherwise guest
selection skips the configured node key among local default identities. Set
``PROXMOX_TEST_IMAGE_STORAGE`` to choose the download staging pool.

The test refuses pre-existing guest names and IDs. It cleans up a successfully
created guest and reports cleanup failures. Inspect the lab after an uncertain
create or destroy result before retrying.
"""

from __future__ import annotations

import ipaddress
import io
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from lib.cloud_images import DEFAULT_DEBIAN_BASE, resolve_cloud_image
from lib.config import SetupConfig
from lib.proxmox.guest import _resolve_public_key_path, _ssh_opts, _wait_for_guest_ssh, resolve_guest_ssh_key
from lib.proxmox.vm import provision_vm
from lib.proxmox.hosts import ProxmoxHost
from lib.proxmox.manage import (
    ContainerInfo,
    _run_on_host,
    destroy_container,
    get_container_config,
    get_container_status,
    health_check,
    list_containers,
    start_container,
    stop_container,
)
from lib.setup_rules.network import validate_network_setup_settings
from lib.setup_rules.virtual_machines import validate_hosted_flags
from lib.ssh_utils import build_ssh_command, workspace_pinned_ssh
from lib.validation import (
    validate_network_interface_name,
    validate_proxmox_storage_name,
    validate_system_hostname,
)
from tests.expensive_support import expensive


def _env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    if value is None or value == "":
        return default
    return value


def _guest_type_from_env() -> str:
    explicit = (_env("PROXMOX_TEST_GUEST_TYPE") or "").strip().lower()
    if explicit in {"vm", "lxc"}:
        return explicit
    if explicit:
        raise ValueError(
            "PROXMOX_TEST_GUEST_TYPE must be 'vm' or 'lxc' "
            f"(got {explicit!r})"
        )
    if _env("PROXMOX_TEST_TEMPLATE"):
        return "lxc"
    return "vm"


def _required_env_missing() -> list[str]:
    missing: list[str] = []
    guest_type = _guest_type_from_env()
    required_vars = ["PROXMOX_TEST_HOST"]
    if guest_type == "vm":
        required_vars.append("PROXMOX_TEST_IP")
    else:
        required_vars.append("PROXMOX_TEST_TEMPLATE")
    for var in required_vars:
        if not _env(var):
            missing.append(var)
    return missing


def _live_host_from_env() -> ProxmoxHost:
    return ProxmoxHost(
        name=_env("PROXMOX_TEST_HOST_NAME", "live-test") or "live-test",
        address=_env("PROXMOX_TEST_HOST") or "",
        user=_env("PROXMOX_TEST_USER", "root") or "root",
        ssh_key=_env("PROXMOX_TEST_SSH_KEY"),
    )


def _vm_config(host: ProxmoxHost, hostname: str, storage: str) -> SetupConfig:
    cidr = _env("PROXMOX_TEST_IP") or ""
    if "/" not in cidr:
        raise ValueError("PROXMOX_TEST_IP requires an IPv4 address with a CIDR prefix")
    bridge = _env("PROXMOX_TEST_BRIDGE")
    if bridge is not None:
        validate_network_interface_name(bridge)
    guest_key = _env("PROXMOX_TEST_GUEST_KEY") or resolve_guest_ssh_key(node_key=host.ssh_key)
    if not guest_key or not _resolve_public_key_path(guest_key):
        raise ValueError("PROXMOX_TEST_GUEST_KEY requires a readable private key and .pub file")
    config = SetupConfig(
        host=str(ipaddress.IPv4Interface(cidr).ip),
        static_ipv4=cidr,
        username="root",
        system_type="server_web",
        machine_type="vm",
        system_hostname=hostname,
        hosted_node=host.address,
        hosted_user=host.user,
        hosted_key=host.ssh_key,
        hosted_bridge=bridge,
        ssh_key=os.path.abspath(os.path.expanduser(guest_key)),
        guest_autostart=False,
        container_memory="2G",
        container_storage=[["root", storage, "10G"]],
        container_cores=1,
        container_base=_env("PROXMOX_TEST_BASE") or DEFAULT_DEBIAN_BASE,
        vm_image=_env("PROXMOX_TEST_IMAGE"),
        vm_image_sha512=_env("PROXMOX_TEST_IMAGE_SHA512"),
        vm_image_storage=_env("PROXMOX_TEST_IMAGE_STORAGE"),
    )
    validate_network_setup_settings(config)
    validate_hosted_flags(config)
    if config.host == host.address:
        raise ValueError("The VM fixture and Proxmox host must use different addresses")
    return config


def check_live_proxmox_prereqs() -> list[str]:
    """Return prerequisite errors for the destructive live Proxmox test."""
    errors: list[str] = []
    try:
        guest_type = _guest_type_from_env()
    except ValueError as exc:
        return [str(exc)]

    missing = _required_env_missing()
    if missing:
        errors.append("missing required env vars: " + ", ".join(missing))

    ssh_key = _env("PROXMOX_TEST_SSH_KEY")
    if ssh_key and not Path(ssh_key).expanduser().exists():
        errors.append(f"PROXMOX_TEST_SSH_KEY does not exist: {ssh_key}")

    if guest_type == "lxc":
        vmid_raw = _env("PROXMOX_TEST_VMID", "9999") or "9999"
        try:
            vmid = int(vmid_raw)
        except ValueError:
            errors.append(f"PROXMOX_TEST_VMID must be an integer: {vmid_raw!r}")
        else:
            if not 100 <= vmid <= 999999999:
                errors.append("PROXMOX_TEST_VMID must be between 100 and 999999999")
    elif _env("PROXMOX_TEST_IP"):
        try:
            _vm_config(_live_host_from_env(), "basaltwater-live-vm",
                       _env("PROXMOX_TEST_STORAGE") or "local-lvm")
        except ValueError as exc:
            errors.append(f"Invalid VM fixture configuration: {exc}")

    if not errors:
        host = _live_host_from_env()
        command_name = "qm" if guest_type == "vm" else "pct"
        result = _run_on_host(host, f"command -v {command_name} >/dev/null")
        if result.returncode != 0:
            errors.append(
                f"cannot reach Proxmox host or '{command_name}' is unavailable "
                f"(rc={result.returncode}, stderr={result.stderr.strip()!r})"
            )
    return errors


@expensive(
    "live_proxmox",
    "Creates and destroys a real Proxmox guest on a host",
)
class TestProxmoxLiveLifecycle(unittest.TestCase):
    """Round-trip: create, list, start, stop, destroy a real guest."""

    @classmethod
    def setUpClass(cls) -> None:
        try:
            cls.guest_type = _guest_type_from_env()
        except ValueError as exc:
            raise unittest.SkipTest(str(exc)) from exc

        missing = _required_env_missing()
        if missing:
            raise unittest.SkipTest(
                "Missing required env vars for live Proxmox test: "
                + ", ".join(missing)
            )
        cls.host = _live_host_from_env()
        cls.storage = _env("PROXMOX_TEST_STORAGE", "local-lvm") or "local-lvm"
        validate_proxmox_storage_name(cls.storage, "PROXMOX_TEST_STORAGE")
        cls.hostname = validate_system_hostname(
            _env("PROXMOX_TEST_HOSTNAME") or f"basaltwater-live-{cls.guest_type}-{uuid4().hex[:12]}"
        )
        cls.password = _env("PROXMOX_TEST_PASSWORD")

        if cls.guest_type == "vm":
            cls.vm_config = _vm_config(cls.host, cls.hostname, cls.storage)
            cls.template = None
            cls.bridge = None
            cls.vmid = None
        else:
            cls.template = _env("PROXMOX_TEST_TEMPLATE") or ""
            cls.bridge = validate_network_interface_name(_env("PROXMOX_TEST_BRIDGE") or "vmbr0")
            cls.vmid = int(_env("PROXMOX_TEST_VMID", "9999") or "9999")
            if not 100 <= cls.vmid <= 999999999:
                raise ValueError("PROXMOX_TEST_VMID must be between 100 and 999999999")

    def setUp(self) -> None:
        for guest in list_containers(self.host):
            if guest.vmid == self.vmid or guest.name.lower() == self.hostname.lower():
                self.fail(f"Live test fixture conflicts with existing guest {guest.vmid}; choose a new name or ID")

    def _destroy_owned_guest(self, vmid: int) -> None:
        guest = next((row for row in list_containers(self.host) if row.vmid == vmid), None)
        if guest is None or guest.name != self.hostname or guest.guest_type != self.guest_type:
            self.fail(f"Live test guest {vmid} no longer matches the created fixture; inspect before cleanup")
        destroy_container(self.host, vmid, purge=True)
        self.assertNotIn(vmid, {row.vmid for row in list_containers(self.host)},
                         "Guest still present after destroy")

    def _create_lxc(self) -> int:
        assert self.template is not None
        assert self.bridge is not None
        assert self.vmid is not None
        password = f" --password {shlex.quote(self.password)}" if self.password else ""
        cmd = (
            f"pct create {self.vmid} {shlex.quote(self.template)} "
            f"--hostname {shlex.quote(self.hostname)} "
            f"--memory 256 --cores 1 --rootfs {shlex.quote(f'{self.storage}:1')} "
            f"--net0 {shlex.quote(f'name=eth0,bridge={self.bridge},ip=dhcp,type=veth')} "
            f"--unprivileged 1 --start 0{password}"
        )
        result = _run_on_host(self.host, cmd, log_cmd=f"pct create {self.vmid}")
        if result.returncode != 0:
            self.fail(
                f"pct create failed (rc={result.returncode}): "
                f"stdout={result.stdout!r} stderr={result.stderr!r}"
            )
        return self.vmid

    def _create_vm(self) -> int:
        config = self.vm_config
        vmid = provision_vm(config, image=config.vm_image, require_new_vm=True)
        if vmid is None:
            self.fail("Provisioning did not return a new VMID")
        return vmid

    def _check_vm_boot(self, vmid: int) -> str:
        config = self.vm_config
        hardware = get_container_config(self.host, vmid)
        self.assertNotIn("cicustom", hardware)
        self.assertEqual(hardware.get("serial0"), "socket")
        with workspace_pinned_ssh(config.host):
            command = build_ssh_command(
                config.host, "root", config.ssh_key, batch_mode=True,
                remote_command=(
                    "set -eu; timeout 120 cloud-init status --wait >/dev/null; "
                    "grep -qxF 'manual_cache_clean: true' /etc/cloud/cloud.cfg.d/99-basaltwater-instance.cfg; "
                    "systemctl is-active --quiet qemu-guest-agent; "
                    ". /etc/os-release; echo \"$ID $VERSION_ID\"; cat /etc/machine-id; "
                    "df -B1 --output=size / | tail -1"
                ),
            )
        result = subprocess.run(command, capture_output=True, text=True, timeout=165)
        self.assertEqual(result.returncode, 0, result.stderr)
        release, identity, root_size = result.stdout.splitlines()
        self.assertRegex(identity, r"^[0-9a-f]{32}$")
        if not config.vm_image:
            image = resolve_cloud_image(config.container_base)
            self.assertEqual(release, f"debian {image['version']}")
            # Allow room for boot partitions and filesystem metadata on the
            # 10 GiB disk, but catch an unexpanded vendor filesystem.
            self.assertGreater(int(root_size), 9 * 1024**3)
            expected = "virtio" if image["codename"] == "trixie" else "serial0"
            self.assertEqual(hardware.get("vga"), expected)
        return identity

    def _create(self) -> int:
        if self.guest_type == "vm":
            return self._create_vm()
        return self._create_lxc()

    def test_full_lifecycle(self) -> None:
        # Create
        vmid = self._create()
        self.addCleanup(self._destroy_owned_guest, vmid)

        # List should include our VMID
        containers = list_containers(self.host)
        guests = {c.vmid: c for c in containers}
        self.assertIn(
            vmid, guests,
            f"VMID {vmid} not in list: {sorted(guests)}",
        )
        self.assertEqual(guests[vmid].guest_type, self.guest_type)
        self.assertEqual(guests[vmid].name, self.hostname)

        status = get_container_status(self.host, vmid)
        expected_initial_status = "running" if self.guest_type == "vm" else "stopped"
        self.assertEqual(status, expected_initial_status)
        original_identity = self._check_vm_boot(vmid) if self.guest_type == "vm" else None
        if status == "running":
            stop_container(self.host, vmid)
            self.assertEqual(get_container_status(self.host, vmid), "stopped")

        # Start it
        start_container(self.host, vmid)
        self.assertEqual(get_container_status(self.host, vmid), "running")
        if self.guest_type == "vm":
            # QEMU can report running before the guest can handle a shutdown.
            _wait_for_guest_ssh(
                self.vm_config.host, self.host.address, self.host.user,
                _ssh_opts(self.host.ssh_key), timeout=120, label="VM",
            )
            self.assertEqual(self._check_vm_boot(vmid), original_identity)

        # ICMP and node-originated SSH may be filtered. The VM's configured
        # address must still match the one verified by pinned SSH above.
        report = health_check(self.host, vmid, probe_ssh=self.guest_type == "vm")
        self.assertEqual(report.status, "running")
        self.assertEqual(report.guest_type, self.guest_type)
        if self.guest_type == "vm":
            self.assertEqual(report.ip, self.vm_config.host)
            self.assertIsNotNone(report.pingable, report.notes)
            self.assertIsNotNone(report.ssh_open, report.notes)

        # Stop it gracefully
        stop_container(self.host, vmid)
        self.assertEqual(get_container_status(self.host, vmid), "stopped")


class TestLiveProxmoxSafety(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = TestProxmoxLiveLifecycle("test_full_lifecycle")
        self.fixture.host = ProxmoxHost(name="lab", address="192.0.2.10", user="root")
        self.fixture.hostname = "owned-lxc"
        self.fixture.guest_type = "lxc"
        self.fixture.vmid = 9999

    @patch("lib.proxmox.guest.subprocess.run")
    def test_vm_lookup_logs_commands_without_a_spurious_container_warning(self, run) -> None:
        run.side_effect = [
            subprocess.CompletedProcess([], 2, "", "Configuration file 'nodes/lab/lxc/123.conf' does not exist"),
            subprocess.CompletedProcess([], 0, "status: running\n", ""),
        ]
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(get_container_status(self.fixture.host, 123), "running")
        self.assertIn("pct status 123", output.getvalue())
        self.assertIn("qm status 123", output.getvalue())
        self.assertNotIn("Warning", output.getvalue())

    def test_existing_fixture_id_or_name_is_refused_before_create(self) -> None:
        for vmid, name in ((9999, "other"), (100, "OWNED-LXC")):
            with self.subTest(vmid=vmid), \
                 patch(f"{__name__}.list_containers", return_value=[ContainerInfo(vmid, "stopped", name)]), \
                 patch(f"{__name__}.destroy_container") as destroy:
                with self.assertRaisesRegex(AssertionError, "conflicts with existing guest"):
                    self.fixture.setUp()
                destroy.assert_not_called()

    def test_changed_fixture_identity_is_refused_at_cleanup(self) -> None:
        guest = ContainerInfo(9999, "stopped", "replacement")
        with patch(f"{__name__}.list_containers", return_value=[guest]), \
             patch(f"{__name__}.destroy_container") as destroy:
            with self.assertRaisesRegex(AssertionError, "no longer matches"):
                self.fixture._destroy_owned_guest(9999)
        destroy.assert_not_called()

    def _vm_environment(self) -> dict[str, str]:
        key = Path(self.enterContext(tempfile.TemporaryDirectory())) / "fixture"
        key.write_text("test private key")
        key.with_suffix(".pub").write_text("test public key")
        return {
            "PROXMOX_TEST_HOST": self.fixture.host.address,
            "PROXMOX_TEST_IP": "192.0.2.21/24",
            "PROXMOX_TEST_SSH_KEY": str(key),
            "PROXMOX_TEST_GUEST_KEY": str(key),
        }

    def test_vm_fixture_passes_cidr_and_key_to_provisioning(self) -> None:
        env = self._vm_environment()
        with patch.dict(os.environ, env, clear=True):
            config = _vm_config(_live_host_from_env(), "owned-vm", "local-lvm")
        self.assertEqual(config.host, "192.0.2.21")
        self.assertEqual(config.static_ipv4, "192.0.2.21/24")
        self.assertEqual(config.ssh_key, env["PROXMOX_TEST_SSH_KEY"])
        self.assertEqual(config.container_base, "debian")
        self.assertFalse(config.guest_autostart)

    def test_vm_fixture_uses_separate_guest_identity_and_returned_id(self) -> None:
        env = self._vm_environment()
        env["PROXMOX_TEST_GUEST_KEY"] = self._vm_environment()["PROXMOX_TEST_SSH_KEY"]
        env["PROXMOX_TEST_IMAGE_STORAGE"] = "staging"
        with patch.dict(os.environ, env, clear=True):
            config = _vm_config(_live_host_from_env(), "owned-vm", "local-lvm")
        self.assertEqual(config.hosted_key, env["PROXMOX_TEST_SSH_KEY"])
        self.assertEqual(config.ssh_key, env["PROXMOX_TEST_GUEST_KEY"])
        self.assertEqual(config.vm_image_storage, "staging")
        self.fixture.vm_config = config
        with patch(f"{__name__}.provision_vm", return_value=123) as provision:
            self.assertEqual(self.fixture._create_vm(), 123)
        provision.assert_called_once_with(config, image=None, require_new_vm=True)

    def test_vm_boot_checks_catalog_release_with_pinned_ssh(self) -> None:
        env = self._vm_environment() | {"PROXMOX_TEST_BASE": "debian-12"}
        with patch.dict(os.environ, env, clear=True):
            self.fixture.vm_config = _vm_config(_live_host_from_env(), "owned-vm", "local-lvm")
        hardware = {"serial0": "socket", "vga": "serial0"}
        identity = "a" * 32
        with patch(f"{__name__}.get_container_config", return_value=hardware), \
             patch("subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, f"debian 12\n{identity}\n10000000000\n", "")
            self.assertEqual(self.fixture._check_vm_boot(123), identity)
            command = run.call_args.args[0]
            self.assertIn("StrictHostKeyChecking=yes", command)
            self.assertIn("HostKeyAlgorithms=ssh-ed25519", command)
            self.assertIn("BatchMode=yes", command)
            self.assertIn("cloud-init status --wait", command[-1])
            for release, size in (("13", 10000000000), ("12", 2000000000)):
                run.return_value = subprocess.CompletedProcess([], 0, f"debian {release}\n{identity}\n{size}\n", "")
                with self.subTest(release=release, size=size), self.assertRaises(AssertionError):
                    self.fixture._check_vm_boot(123)

    def test_vm_fixture_selects_catalog_release_or_verified_image(self) -> None:
        env = self._vm_environment()
        with patch.dict(os.environ, env, clear=True):
            os.environ["PROXMOX_TEST_BASE"] = "debian-12"
            config = _vm_config(_live_host_from_env(), "owned-vm", "local-lvm")
            self.assertEqual(config.container_base, "debian-12")
            self.assertIsNone(config.vm_image)
            os.environ["PROXMOX_TEST_IMAGE"] = "https://example.test/guest.qcow2"
            os.environ["PROXMOX_TEST_IMAGE_SHA512"] = "a" * 128
            config = _vm_config(_live_host_from_env(), "owned-vm", "local-lvm")
            self.assertEqual(config.vm_image, "https://example.test/guest.qcow2")
            self.assertEqual(config.vm_image_sha512, "a" * 128)

    def test_vm_preflight_rejects_invalid_image_selection_before_ssh(self) -> None:
        env = self._vm_environment()
        for options, error in (
            ({"PROXMOX_TEST_GUEST_KEY": env["PROXMOX_TEST_SSH_KEY"] + ".missing"}, "PROXMOX_TEST_GUEST_KEY"),
            ({"PROXMOX_TEST_BASE": "unknown"}, "No cloud image"),
            ({"PROXMOX_TEST_IMAGE": "https://example.test/guest.qcow2"}, "--image-sha512"),
            ({"PROXMOX_TEST_IMAGE_SHA512": "a" * 128}, "--image-sha512 requires --image"),
        ):
            with self.subTest(options=options), patch.dict(os.environ, env | options, clear=True), \
                 patch(f"{__name__}._run_on_host") as run:
                self.assertIn(error, " ".join(check_live_proxmox_prereqs()))
                run.assert_not_called()

    def test_vm_preflight_rejects_a_bare_address_before_ssh(self) -> None:
        env = {"PROXMOX_TEST_HOST": "192.0.2.10", "PROXMOX_TEST_IP": "192.0.2.21"}
        with patch.dict(os.environ, env, clear=True), \
             patch(f"{__name__}._run_on_host") as run:
            self.assertIn("CIDR prefix", " ".join(check_live_proxmox_prereqs()))
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
