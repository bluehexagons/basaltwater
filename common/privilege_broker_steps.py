"""Install the local approval engine and independently selected review surfaces."""

from __future__ import annotations

import grp
from collections.abc import Callable
from contextlib import contextmanager
import json
import os
import pwd
import re
import secrets
import shutil
import socket
import ssl
import stat
import tempfile
import time
from urllib.parse import urlsplit

from lib.atomic_io import remove_file_durable, write_json_atomic, write_text_atomic
from lib.machine_state import can_manage_system_services, is_vm
from lib.operation_state import OperationStateStore
from lib.privilege_auth import validate_auth
from lib.privilege_escalation import has_sudo_grants
from lib.privilege_policy import (
    CONFIG_DIR, DEFAULT_REQUEST_TTL_SECONDS, MAX_REQUEST_TTL_SECONDS, PANEL_APPROVAL_SOCKET, POLICY_PATH, WEB_USER, load_policy, protected_path, validate_policy,
)
from lib.privilege_setup import approval_origin, broker_enabled, integrated_approvals, privilege_broker_origin, validate_broker_settings
from lib.remote_utils import is_dry_run, is_service_active, missing_packages, run
from lib.setup_directories import directory_fd
from lib.software_requests import SOFTWARE_PROFILES
from lib.unit_transaction import disable_unit_links, inspect_unit_state, snapshot_unit_file
from lib.validators import validate_username

MARKER = "# Managed by basaltwater privilege broker"
BROKER = "basaltwater-privilege-broker"
WEB = "basaltwater-privilege-approval"
AUTH_PATH = CONFIG_DIR + "/auth.json"
POLKIT_PATH = "/etc/polkit-1/rules.d/00-basaltwater-privilege-broker.rules"
UNIT_ROOT = "/etc/systemd/system"


def _marker(path: str) -> str:
    return "// Managed by basaltwater privilege broker" if path == POLKIT_PATH else MARKER


def _managed_write(path: str, content: str) -> None:
    if os.path.lexists(path):
        protected_path(path)
        with open(path, encoding="utf-8") as source:
            if not source.read().startswith(_marker(path) + "\n"):
                raise ValueError(f"Refusing to replace unmanaged file: {path}")
    else:
        protected_path(os.path.dirname(path), directory=True)
    write_text_atomic(path, content, mode=0o644)


def _account_is_locked(username: str) -> bool:
    """Return whether /etc/shadow already records a locked password field."""
    try:
        fd = os.open("/etc/shadow", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as shadow:
            info = os.fstat(shadow.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != 0:
                return False
            prefix = username + ":"
            for line in shadow:
                if line.startswith(prefix):
                    parts = line.split(":", 2)
                    return len(parts) >= 2 and parts[1].startswith(("!", "*"))
    except OSError:
        return False
    return False


def _protected_entry(path: str, *, directory: bool = False) -> None:
    """Validate one child entry beneath an already-verified protected directory."""
    info = os.lstat(path)
    if (
        info.st_uid != 0
        or info.st_mode & 0o022
        or (directory and not stat.S_ISDIR(info.st_mode))
        or (not directory and not stat.S_ISREG(info.st_mode))
    ):
        raise ValueError(f"Unsafe privileged path: {path}")


def _approval_account():
    if not validate_username(WEB_USER):
        raise ValueError("Invalid approval service username")
    try:
        account = pwd.getpwnam(WEB_USER)
    except KeyError:
        run(["useradd", "--system", "--user-group", "--home-dir", "/nonexistent",
             "--no-create-home", "--shell", "/usr/sbin/nologin", WEB_USER])
        account = pwd.getpwnam(WEB_USER)
    group = grp.getgrgid(account.pw_gid)
    if (not 0 < account.pw_uid < 1000 or account.pw_gid == 0 or account.pw_dir != "/nonexistent"
        or account.pw_shell not in {"/usr/sbin/nologin", "/sbin/nologin"}
        or group.gr_name != WEB_USER or group.gr_mem
        or os.getgrouplist(WEB_USER, account.pw_gid) != [account.pw_gid]
        or any(p.pw_uid == account.pw_uid and p.pw_name != WEB_USER for p in pwd.getpwall())
        or any(p.pw_gid == account.pw_gid and p.pw_name != WEB_USER for p in pwd.getpwall())):
        raise ValueError("Approval service requires a dedicated locked identity and private group")
    if not _account_is_locked(WEB_USER):
        run(["usermod", "--lock", WEB_USER])
    return account


def render_units(*, panel_origin: str | None = None, standalone: bool = True,
                 standalone_origin: str | None = None, username: str = "",
                 panel_origins: tuple[str, ...] = ()) -> dict[str, str]:
    panel = ""
    if panel_origin:
        panel = (f"RuntimeDirectory={WEB}\nRuntimeDirectoryMode=0711\n"
                 "SupplementaryGroups=www-data\n"
                 f"Environment=BASALTWATER_PANEL_ORIGIN={panel_origin}\n"
                 f"Environment=BASALTWATER_PANEL_ORIGINS={','.join(panel_origins or (panel_origin,))}\n"
                 f"Environment=BASALTWATER_PANEL_USER={username}\n")
    credentials = (f"LoadCredential=auth:{AUTH_PATH}\n"
                   f"LoadCredential=cert:{CONFIG_DIR}/server.crt\n"
                   f"LoadCredential=key:{CONFIG_DIR}/server.key\n") if standalone else ""
    if standalone and standalone_origin:
        panel += f"Environment=BASALTWATER_STANDALONE_ORIGIN={standalone_origin}\n"
    common = """NoNewPrivileges=true
PrivateTmp=true
PrivateDevices=true
ProtectSystem=strict
ProtectHome=true
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
RestrictSUIDSGID=true
LimitCORE=0
LockPersonality=true
UMask=0077
MemoryMax=192M
TasksMax=32
Restart=on-failure
RestartSec=5
"""
    return {
        BROKER: f"""{MARKER}
[Unit]
Description=basaltwater agent privilege broker
After=network.target
[Service]
# Runs as root. With User=root, systemd would drop CAP_SETUID, which sudo needs to list grants.
RuntimeDirectory={BROKER}
RuntimeDirectoryMode=0755
StateDirectory={BROKER} basaltwater-root-locks
StateDirectoryMode=0700
ExecStart=/usr/bin/python3 -I /opt/basaltwater/common/service_tools/privilege_broker.py
RestrictAddressFamilies=AF_UNIX
{common}
[Install]
WantedBy=multi-user.target
""",
        WEB: f"""{MARKER}
[Unit]
Description=basaltwater privilege approval service
Requires={BROKER}.service
After={BROKER}.service network.target
[Service]
User={WEB_USER}
Group={WEB_USER}
{panel}{credentials}Environment=BASALTWATER_STANDALONE={'1' if standalone else '0'}
ExecStart=/usr/bin/python3 -I /opt/basaltwater/common/service_tools/privilege_approval.py
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
CapabilityBoundingSet=
{common}
[Install]
WantedBy=multi-user.target
""",
    }


def _stop(
    before_runtime_disable: Callable[[str], None],
    *,
    preserve_enabled: bool = False,
) -> None:
    # A missing fragment does not mean the manager unloaded the running unit
    # (including its LoadCredential copies). Inspect both names regardless.
    _check_managed_fragments()
    states = {name: inspect_unit_state(name + ".service") for name in (WEB, BROKER)}
    for name in (WEB, BROKER):
        unit = name + ".service"
        path = f"{UNIT_ROOT}/{unit}"
        state = states[name]
        if state["LoadState"] != "not-found" or state["ActiveState"] != "inactive":
            run(["systemctl", "stop", unit])
        keep_enabled = preserve_enabled and state["UnitFileState"] == "enabled"
        if not keep_enabled and (os.path.lexists(path) or state["UnitFileState"] in {"enabled", "enabled-runtime"}):
            actual = disable_unit_links(unit, state["UnitFileState"],
                                        before_runtime_disable=lambda: before_runtime_disable(name))
        else:
            actual = inspect_unit_state(unit)
        if (actual["ActiveState"] != "inactive"
                or (not keep_enabled and actual["UnitFileState"] in {"enabled", "enabled-runtime"})):
            raise RuntimeError("Privilege approval service did not stop and disable: " + name)


def _broker_units_loaded_unchanged(
    units: dict[str, str],
    files: dict[str, dict | None],
    states: dict[str, dict[str, str]],
) -> bool:
    """Return whether both broker units already match disk, systemd cache, and enablement."""
    expected_uid, expected_gid = os.geteuid(), os.getegid()
    for name in (BROKER, WEB):
        content = units.get(name)
        path = f"{UNIT_ROOT}/{name}.service"
        if (
            content is None
            or files.get(path) != dict(content=content, mode=0o644, uid=expected_uid, gid=expected_gid)
            or states[name].get("LoadState") != "loaded"
            or states[name].get("UnitFileState") != "enabled"
        ):
            return False
    for name in (BROKER, WEB):
        unit = name + ".service"
        path = os.path.abspath(f"{UNIT_ROOT}/{unit}")
        result = run(
            ["systemctl", "show", unit, "--property=LoadState,FragmentPath,NeedDaemonReload,UnitFileState", "--no-pager"],
            capture_output=True,
            timeout=120,
        )
        loaded = dict(line.split("=", 1) for line in (getattr(result, "stdout", None) or "").splitlines() if "=" in line)
        if (
            loaded.get("LoadState") != "loaded"
            or loaded.get("FragmentPath") != path
            or loaded.get("NeedDaemonReload") != "no"
            or loaded.get("UnitFileState") != "enabled"
        ):
            return False
    return True


def _check_managed_fragments() -> None:
    for path in (f"{UNIT_ROOT}/{WEB}.service", f"{UNIT_ROOT}/{BROKER}.service", POLKIT_PATH):
        if os.path.lexists(path):
            protected_path(path)
            snapshot = snapshot_unit_file(path)
            if snapshot is None or not snapshot["content"].startswith(_marker(path) + "\n"):
                raise ValueError(f"Refusing to change unmanaged file: {path}")


class BrokerRecoveryError(RuntimeError):
    """Private snapshots and the operation guard must survive uncertain recovery."""


def _configuration_directories() -> tuple[str, ...]:
    return (os.path.dirname(CONFIG_DIR), CONFIG_DIR,
            os.path.dirname(os.path.dirname(POLKIT_PATH)), os.path.dirname(POLKIT_PATH))


def _snapshot_configuration_directories() -> dict[str, dict[str, int] | None]:
    directories = {}
    for path in dict.fromkeys(_configuration_directories()):
        if os.path.lexists(path):
            protected_path(path, directory=True)
            with directory_fd(path) as descriptor:
                info = os.fstat(descriptor)
            if info.st_uid != 0 or info.st_mode & 0o022:
                raise ValueError(f"Unsafe privilege configuration directory: {path}")
            directories[path] = dict(mode=stat.S_IMODE(info.st_mode), uid=info.st_uid, gid=info.st_gid)
        else:
            directories[path] = None
    return directories


@contextmanager
def _broker_transaction():
    # Unit replacement alone cannot cover credential publication or the HTTPS
    # readiness gate. Share its bounded snapshots/state probes, but own one
    # operation through application readiness and rollback of all broker files.
    protected_path(UNIT_ROOT, directory=True)
    store = OperationStateStore(UNIT_ROOT + "/.basaltwater-privilege-operation.json")
    backup_dir = ""
    resolved = False
    modified = False
    try:
        record = store.begin("privilege-broker", CONFIG_DIR, "staging")
        try:
            _check_managed_fragments()
            paths = (POLICY_PATH, AUTH_PATH, CONFIG_DIR + "/server.crt", CONFIG_DIR + "/server.key",
                     POLKIT_PATH, f"{UNIT_ROOT}/{BROKER}.service", f"{UNIT_ROOT}/{WEB}.service")
            files = {}
            for path in paths:
                if os.path.lexists(path):
                    protected_path(path)
                files[path] = snapshot_unit_file(path)
            directories = _snapshot_configuration_directories()
            states = {name: inspect_unit_state(name + ".service") for name in (BROKER, WEB)}
            backup_dir = tempfile.mkdtemp(prefix=".basaltwater-privilege-", dir=UNIT_ROOT)
            context = {"backup_dir": backup_dir}
            store.transition(record.operation_id, "snapshotting", context=context)
            write_json_atomic(backup_dir + "/previous.json", dict(files=files, directories=directories, states=states), mode=0o600)

            def record_runtime_enablement(name: str) -> None:
                unit = name + ".service"
                also_runtime_enabled = context.get("also_runtime_enabled", [])
                if states[name]["UnitFileState"] == "enabled" and unit not in also_runtime_enabled:
                    updated = [*also_runtime_enabled, unit]
                    store.transition(record.operation_id, "disabling-runtime-links",
                                     context={**context, "also_runtime_enabled": updated})
                    context["also_runtime_enabled"] = updated

            def stop(*, preserve_enabled: bool = False) -> None:
                _stop(record_runtime_enablement, preserve_enabled=preserve_enabled)

            def begin_changes(units=None):
                nonlocal modified, directories
                units_unchanged_loaded = bool(units) and _broker_units_loaded_unchanged(units, files, states)
                if units and not units_unchanged_loaded:
                    candidates = []
                    for name, content in units.items():
                        path = backup_dir + "/" + name + ".service"
                        write_text_atomic(path, content, mode=0o644)
                        candidates.append(path)
                    run(["systemd-analyze", "verify", *candidates])
                # Prerequisites retain their shared certificate effects. Capture
                # directory metadata after those effects, before broker changes,
                # so rollback removes only directories created by the broker.
                directories = _snapshot_configuration_directories()
                write_json_atomic(backup_dir + "/previous.json", dict(files=files, directories=directories, states=states), mode=0o600)
                store.transition(record.operation_id, "replacing")
                modified = True
                stop.units_unchanged_loaded = units_unchanged_loaded
                return stop

            yield begin_changes
            store.complete(record.operation_id)
            resolved = True
        except BaseException:
            errors = []

            def attempt(action):
                try:
                    action()
                    return True
                except BaseException as exc:
                    errors.append(type(exc).__name__)
                    return False

            if modified:
                attempt(lambda: store.transition(record.operation_id, "rolling-back"))
                # Never publish credentials or restart the old group unless
                # every new process is observed quiescent first.
                if attempt(stop):
                    for path, previous in files.items():
                        if previous is None:
                            attempt(lambda path=path: remove_file_durable(path))
                        else:
                            attempt(lambda path=path, previous=previous: write_text_atomic(path, **previous))
                    for path, previous in reversed(tuple(directories.items())):
                        def restore_directory(path=path, previous=previous):
                            if previous is None:
                                if os.path.lexists(path):
                                    os.rmdir(path)
                                    with directory_fd(os.path.dirname(path)) as descriptor:
                                        os.fsync(descriptor)
                            else:
                                with directory_fd(path) as descriptor:
                                    os.fchown(descriptor, previous["uid"], previous["gid"])
                                    os.fchmod(descriptor, previous["mode"])
                                    os.fsync(descriptor)
                        attempt(restore_directory)
                    attempt(lambda: run(["systemctl", "daemon-reload"]))
                    if not errors:
                        for name, previous in states.items():
                            if previous["UnitFileState"] in {"enabled", "enabled-runtime"}:
                                flags = ["--runtime"] if previous["UnitFileState"] == "enabled-runtime" else []
                                attempt(lambda name=name, flags=flags: run(["systemctl", "enable", *flags, name + ".service"]))
                            if name + ".service" in context.get("also_runtime_enabled", []):
                                attempt(lambda name=name: run(["systemctl", "enable", "--runtime", name + ".service"]))
                            if previous["ActiveState"] == "active":
                                attempt(lambda name=name: run(["systemctl", "restart", name + ".service"]))
                        for name, previous in states.items():
                            def verify(name=name, previous=previous):
                                actual = inspect_unit_state(name + ".service")
                                expected_active = "active" if previous["ActiveState"] == "active" else "inactive"
                                if actual["ActiveState"] != expected_active or actual["UnitFileState"] != previous["UnitFileState"]:
                                    raise RuntimeError("Restored privilege service state did not match")
                            attempt(verify)
                        if states[WEB]["ActiveState"] == "active":
                            def ready():
                                previous_policy = files[POLICY_PATH]
                                if previous_policy is None:
                                    raise RuntimeError("Previous approval policy is unavailable")
                                previous_unit = files[f"{UNIT_ROOT}/{WEB}.service"]
                                content = previous_unit["content"] if previous_unit else ""
                                standalone = re.search(r"^Environment=BASALTWATER_STANDALONE_ORIGIN=(.+)$", content, re.M)
                                origin = standalone[1] if standalone else json.loads(previous_policy["content"])["origin"]
                                _wait_ready(origin, panel="Environment=BASALTWATER_STANDALONE=0" in content)
                                if standalone and "Environment=BASALTWATER_PANEL_ORIGIN=" in content:
                                    _wait_ready(origin, panel=True)
                            attempt(ready)
            if errors:
                store.transition(record.operation_id, "rollback-failed", status="recovery_required",
                                 context={**context, "errors": errors})
                raise BrokerRecoveryError(f"Privilege broker recovery required; inspect {store.path} and {backup_dir}") from None
            store.complete(record.operation_id, outcome="rolled_back" if modified else "failed")
            resolved = True
            raise
    finally:
        store.close()
        if backup_dir and resolved:
            try:
                shutil.rmtree(backup_dir)
            except OSError as exc:
                print(f"  ⚠ Could not remove privilege broker backup {backup_dir} ({exc})")


def _wait_ready(origin: str, *, panel: bool = False) -> None:
    for _ in range(10):
        ready = _panel_ready() if panel else _https_ready(origin, CONFIG_DIR + "/server.crt")
        if is_service_active(BROKER) and is_service_active(WEB) and ready:
            return
        time.sleep(0.2)
    raise RuntimeError("Privilege approval services did not become active")


def _panel_ready() -> bool:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(1)
            connection.connect(PANEL_APPROVAL_SOCKET)
            # Root is deliberately not a trusted HTTP proxy peer.
            connection.sendall(b"GET /approvals HTTP/1.0\r\n\r\n")
            return connection.recv(1024).startswith(b"HTTP/1.0 403 ")
    except OSError:
        return False


def _https_ready(origin: str, certificate: str) -> bool:
    """Verify the installed leaf certificate and the authentication challenge."""
    parsed = urlsplit(origin)
    context = ssl.create_default_context(cafile=certificate)
    context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    try:
        with socket.create_connection(("127.0.0.1", parsed.port), timeout=1) as connection:
            with context.wrap_socket(connection, server_hostname=parsed.hostname) as tls:
                tls.sendall(f"GET / HTTP/1.0\r\nHost: {parsed.netloc}\r\n\r\n".encode())
                return tls.recv(1024).startswith(b"HTTP/1.0 401 ")
    except OSError:
        return False


def _requester_has_sudo_grants(username: str) -> bool:
    return has_sudo_grants(username, run)


def preflight_vm_operator(username: str) -> None:
    """Reject service identities before setup_user can change their groups."""
    if username in {WEB_USER, "www-data", "root"}:
        raise ValueError("The VM operator must be a non-system account")
    try:
        account = pwd.getpwnam(username)
    except KeyError:
        return  # setup_user will create a regular account
    if account.pw_uid < 1000 or account.pw_uid == 65534:
        raise ValueError("The VM operator must be a non-system account")


def _check_restricted_account(account) -> None:
    from common.agent_security_steps import _AGENT_DENIED_GROUPS, _account_groups

    if not is_vm() or account.pw_uid < 1000 or account.pw_name in {WEB_USER, "www-data"}:
        raise ValueError("--no-sudo requires a non-system VM account")
    if _AGENT_DENIED_GROUPS & _account_groups(account.pw_name, account.pw_gid):
        raise ValueError("Remove requester privileged groups before applying --no-sudo")
    if _requester_has_sudo_grants(account.pw_name):
        raise ValueError("--no-sudo requires an account with no sudoers grants. Remove per-user rules as administrator.")


def _polkit_rule(username: str) -> str:
    if not validate_username(username):
        raise ValueError("Invalid polkit username")
    return (_marker(POLKIT_PATH) + "\n" +
            'polkit.addRule(function(action, subject) {\n'
            f'    if (subject.user === "{username}") return polkit.Result.NO;\n'
            '});\n')


def restricted_polkit_user() -> str | None:
    """Read only the exact rule installed by setup, including older installations."""
    if not os.path.lexists(POLKIT_PATH):
        return None
    protected_path(POLKIT_PATH)
    snapshot = snapshot_unit_file(POLKIT_PATH)
    content = snapshot["content"] if snapshot else ""
    match = re.search(r'subject\.user === "([^"]+)"', content)
    if not match or content != _polkit_rule(match[1]):
        raise ValueError(f"Refusing to change unmanaged or modified file: {POLKIT_PATH}")
    return match[1]


def rename_polkit_user(old_username: str, new_username: str) -> None:
    current = restricted_polkit_user()
    if current == new_username:
        return
    if current != old_username:
        raise ValueError("The managed polkit rule does not match the account being renamed")
    _managed_write(POLKIT_PATH, _polkit_rule(new_username))


def _reconcile_polkit(config) -> None:
    if config.no_sudo is None:
        return
    current = restricted_polkit_user()
    if current is not None and current != config.username:
        raise ValueError("The managed polkit rule belongs to another account")
    if config.no_sudo:
        for directory in (os.path.dirname(os.path.dirname(POLKIT_PATH)), os.path.dirname(POLKIT_PATH)):
            if not os.path.lexists(directory):
                protected_path(os.path.dirname(directory), directory=True)
                with directory_fd(directory, create=True, mode=0o755):
                    pass
            protected_path(directory, directory=True)
        _managed_write(POLKIT_PATH, _polkit_rule(config.username))
    elif current is not None:
        remove_file_durable(POLKIT_PATH)


def configure_sudo_policy(config) -> None:
    """Enforce the account policy even on a VM without an approval service."""
    if is_dry_run():
        print("  [DRY-RUN] Would check account privileges and reconcile polkit access")
        return
    if config.no_sudo:
        _check_restricted_account(pwd.getpwnam(config.username))
    _reconcile_polkit(config)


def preflight_approval_panel_auth(config) -> dict:
    """Check the standalone login before setup changes the operator account."""
    installed = os.path.lexists(AUTH_PATH)
    if installed:
        protected_path(AUTH_PATH)
    if config.privilege_broker_auth:
        auth = validate_auth(json.loads(config.privilege_broker_auth))
    elif installed:
        with open(AUTH_PATH, encoding="utf-8") as source:
            auth = validate_auth(json.load(source))
    else:
        raise ValueError("First installation requires --approval-panel-password")
    if auth["username"] != config.username:
        raise ValueError("Supply --approval-panel-password to update the approval login after a user rename")
    return auth


def configure_privilege_broker(config) -> None:
    validate_broker_settings(config)
    if not broker_enabled(config) and not (config.disable_privilege_broker or config.disable_approval_panel or config.disable_web_panel):
        return
    if is_dry_run():
        print("  [DRY-RUN] Would reconcile the approval engine and selected approval panels")
        return
    if not can_manage_system_services(config.machine_type):
        raise ValueError("Privilege approvals require a system service manager")
    with _broker_transaction() as begin_changes:
        _configure_privilege_broker(config, begin_changes)
    if not broker_enabled(config):
        print("  ✓ Privilege approvals disabled; policy and audit history retained")
    else:
        path = "/approvals" if integrated_approvals(config) else "/"
        print("  ✓ Privilege approvals: " + approval_origin(config) + path)


def _configure_privilege_broker(config, begin_changes) -> None:
    if not broker_enabled(config):
        if config.no_sudo:
            _check_restricted_account(pwd.getpwnam(config.username))
        stop = begin_changes()
        stop()
        _reconcile_polkit(config)
        for path in (f"{UNIT_ROOT}/{WEB}.service", f"{UNIT_ROOT}/{BROKER}.service"):
            if os.path.lexists(path):
                protected_path(path)
                with open(path, encoding="utf-8") as source:
                    if not source.read().startswith(_marker(path) + "\n"):
                        raise ValueError(f"Refusing to remove unmanaged file: {path}")
                remove_file_durable(path)
        for path in (AUTH_PATH, CONFIG_DIR + "/server.crt", CONFIG_DIR + "/server.key"):
            if os.path.lexists(path):
                protected_path(path)
                remove_file_durable(path)
        run(["systemctl", "daemon-reload"])
        stop()
        return
    standalone = config.privilege_broker_port is not None
    if standalone and not is_vm():
        raise ValueError("Standalone approvals are supported on VMs only")
    if config.username == "root":
        from common.web_panel_steps import _ensure_web_panel_service_account

        account = _ensure_web_panel_service_account(config)
    else:
        account = pwd.getpwnam(config.username)
    if (account.pw_name in {WEB_USER, "www-data"} or account.pw_uid == 0
            or standalone and account.pw_uid < 1000):
        raise ValueError("Privilege requester must be a non-system account")
    if config.no_sudo:
        _check_restricted_account(account)
    _approval_account()
    for path in (POLICY_PATH, AUTH_PATH, CONFIG_DIR + "/server.crt", CONFIG_DIR + "/server.key"):
        if os.path.lexists(path):
            protected_path(path)
    auth = preflight_approval_panel_auth(config) if standalone else None
    if os.path.exists(POLICY_PATH):
        policy = load_policy()
        if policy["requester_uid"] != account.pw_uid:
            raise ValueError("Existing broker policy belongs to a different UID; review it as administrator")
        policy["origin"] = approval_origin(config)
    else:
        policy = {"version": 1, "machine": secrets.token_hex(16), "origin": approval_origin(config),
                  "requester_uid": account.pw_uid, "ttl_seconds": DEFAULT_REQUEST_TTL_SECONDS,
                  "max_review_seconds": MAX_REQUEST_TTL_SECONDS, "services": {}, "reboot": "approve",
                  "commands": "approve", "scripts": "approve"}
    validate_policy(policy)
    if config.system_type in SOFTWARE_PROFILES:
        check_apt = ["/usr/bin/python3", "-I", "-c", "import apt, apt_pkg"]
        need_python_apt = run(check_apt, check=False).returncode != 0
        # The secret store encrypts backups and serves SSH keys with these.
        missing = list(missing_packages(("gpg", "openssh-client")))
        if need_python_apt and "python3-apt" not in missing:
            missing.insert(0, "python3-apt")
        if missing:
            run(["apt-get", "install", "-y", *missing])
        if need_python_apt:
            run(check_apt)
    # Every installed Python dependency is part of the privileged boundary.
    for directory in ("/opt/basaltwater/lib", "/opt/basaltwater/common", "/opt/basaltwater/plugins", "/opt/basaltwater/sync", "/opt/basaltwater/smb"):
        protected_path(directory, directory=True)
        for root, directories, files in os.walk(directory):
            if root != directory:
                _protected_entry(root, directory=True)
            for name in directories:
                _protected_entry(os.path.join(root, name), directory=True)
            for name in files:
                _protected_entry(os.path.join(root, name))
    if standalone:
        from common.godot_web_steps import configure_internal_certificate, identities_for_config

        origin = urlsplit(privilege_broker_origin(config))
        identities = identities_for_config(origin.hostname, config.system_hostname)
        cert, key, _ca, _changed = configure_internal_certificate(identities)
    panel_origins = ()
    if integrated_approvals(config):
        from common.godot_web_steps import discover_local_web_identities, identities_for_config, validate_web_identities

        origin = urlsplit(approval_origin(config))
        identities = validate_web_identities([
            *identities_for_config(origin.hostname, config.system_hostname), *discover_local_web_identities(),
        ])
        panel_origins = tuple(f"{origin.scheme}://{'[' + host + ']' if ':' in host else host}:{origin.port}"
                              for host in identities)
    units = render_units(panel_origin=approval_origin(config) if integrated_approvals(config) else None,
                         standalone=standalone, standalone_origin=privilege_broker_origin(config) if standalone else None,
                         username=config.username, panel_origins=panel_origins)
    stop = begin_changes(units)
    units_unchanged_loaded = getattr(stop, "units_unchanged_loaded", False)
    stop(preserve_enabled=units_unchanged_loaded)
    for directory in _configuration_directories():
        if not os.path.lexists(directory):
            protected_path(os.path.dirname(directory), directory=True)
            with directory_fd(directory, create=True, mode=0o755):
                pass
        protected_path(directory, directory=True)
        if directory in (os.path.dirname(CONFIG_DIR), CONFIG_DIR):
            with directory_fd(directory) as descriptor:
                metadata = os.fstat(descriptor)
                if metadata.st_uid != 0 or metadata.st_mode & 0o022:
                    raise ValueError(f"Unsafe privilege configuration directory: {directory}")
                # Reconcile traversal, retaining private credential file modes.
                os.fchown(descriptor, 0, 0)
                os.fchmod(descriptor, 0o755)
                os.fsync(descriptor)
    write_json_atomic(POLICY_PATH, policy, mode=0o644, sort_keys=True)
    if standalone:
        write_json_atomic(AUTH_PATH, auth, mode=0o600)
        for source, destination in ((cert, "server.crt"), (key, "server.key")):
            protected_path(os.path.realpath(source))
            with open(source, encoding="utf-8") as file_obj:
                write_text_atomic(CONFIG_DIR + "/" + destination, file_obj.read(), mode=0o600)
    else:
        for path in (AUTH_PATH, CONFIG_DIR + "/server.crt", CONFIG_DIR + "/server.key"):
            if os.path.lexists(path):
                protected_path(path)
                remove_file_durable(path)
    _reconcile_polkit(config)
    if not units_unchanged_loaded:
        for name, unit in units.items():
            _managed_write(f"{UNIT_ROOT}/{name}.service", unit)
        run(["systemctl", "daemon-reload"])
    # Explicit restarts load new credentials and expire old broker requests.
    for name in (BROKER, WEB):
        if not units_unchanged_loaded:
            run(["systemctl", "enable", name + ".service"])
        run(["systemctl", "restart", name + ".service"])
        state = inspect_unit_state(name + ".service")
        if state["ActiveState"] != "active" or state["UnitFileState"] != "enabled":
            raise RuntimeError("Privilege approval service activation did not verify: " + name)
    if standalone:
        _wait_ready(privilege_broker_origin(config))
    if integrated_approvals(config):
        _wait_ready(approval_origin(config), panel=True)
