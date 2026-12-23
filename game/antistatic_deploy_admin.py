"""Target-local report credentials for manifest-deployed Antistatic servers."""

from __future__ import annotations

import shlex
import stat
from pathlib import Path
from typing import TYPE_CHECKING

from lib.validation import validate_network_port, validate_no_control_characters
from lib.validators import validate_host

if TYPE_CHECKING:
    from lib.config import SetupConfig


UNIT_DIR = Path("/etc/systemd/system")
CREDENTIAL_DIR = Path("/etc/basaltwater-antistatic-deploy-admin")
USERNAME = "ANTISTATIC_ADMIN_USERNAME"
PASSWORD = "ANTISTATIC_ADMIN_PASSWORD"


def normalize_admin_specs(specs: list[list[str]]) -> list[list[str]]:
    if not isinstance(specs, list):
        raise ValueError("Antistatic deployment admin settings must be a list")
    by_domain: dict[str, str] = {}
    for spec in specs:
        if (not isinstance(spec, list) or len(spec) != 2
                or not all(isinstance(item, str) for item in spec)):
            raise ValueError("Antistatic deployment admin requires DOMAIN USERNAME")
        domain, username = spec
        if not validate_host(domain) or "." not in domain or domain.endswith("."):
            raise ValueError("Antistatic deployment admin requires a deployment hostname")
        domain = domain.lower()
        if username != username.strip() or username.startswith("-") or any(c in username for c in ":,"):
            raise ValueError(f"Invalid Antistatic admin username for {domain}")
        validate_no_control_characters(username, "Antistatic admin username")
        if domain in by_domain and by_domain[domain] != username:
            raise ValueError(f"Conflicting Antistatic admin settings for {domain}")
        by_domain[domain] = username
    return [[domain, username] for domain, username in by_domain.items()]


def validate_deploy_admin(config: SetupConfig, *, allow_retained: bool = False) -> None:
    from lib.credentials import get_runtime_credential

    destinations = {
        destination.strip().lower().removesuffix("/")
        for spec, _ in config.deploy_specs or [] for destination in spec.split(",")
    }
    if config.custom_steps:
        raise ValueError("Antistatic deployment admin requires a full setup or patch")
    for domain, username in config.deploy_antistatic_admin or []:
        if domain not in destinations:
            raise ValueError(f"Antistatic admin requires a matching --deploy destination for {domain}")
        if username:
            if not (config.enable_ssl or config.enable_cloudflare):
                raise ValueError("Antistatic deployment admin requires --ssl or --cloudflare")
            password = get_runtime_credential(config, username, service="antistatic-deploy", origin=domain)
            if password is None and not allow_retained:
                raise ValueError(f"Missing Antistatic deployment admin credential for {domain}")
            if password is not None:
                validate_no_control_characters(password, "Antistatic admin password")


def _owned_directory(path: Path, *, mode: int, private: bool = False) -> None:
    path.mkdir(mode=mode, exist_ok=True)
    info = path.lstat()
    unsafe_permissions = 0o077 if private else 0o022
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & unsafe_permissions:
        raise ValueError(f"Unsafe directory for Antistatic deployment admin: {path}")


def _running_admin_matches(unit: str, username: str, password: str) -> bool:
    from lib.remote_utils import run

    pid = run(["systemctl", "show", "-p", "MainPID", "--value", unit], capture_output=True).stdout.strip()
    if not pid.isdecimal() or int(pid) == 0:
        return False
    try:
        entries = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
        environment = dict(entry.split(b"=", 1) for entry in entries if b"=" in entry)
    except FileNotFoundError:
        return False
    return (environment.get(USERNAME.encode(), b"") == username.encode()
            and environment.get(PASSWORD.encode(), b"") == password.encode())


def _apply_admin(domain: str, username: str, password: str | None) -> None:
    from game.antistatic_steps import _quote_systemd_environment_value
    from lib.atomic_io import remove_file_durable, write_text_atomic
    from lib.deployment import DeploymentOrchestrator
    from lib.project_manifest import Component
    from lib.remote_utils import run
    from lib.unit_transaction import snapshot_unit_file, unit_ownership

    deployment = DeploymentOrchestrator()
    root = deployment.get_deployment_path(domain, "/", "antistatic-server")
    component = Component(name="server", type="service", domain=domain, health="/health")
    unit = deployment._service_identity(root, component)[0] + ".service"
    env_file = CREDENTIAL_DIR / f"{unit}.env"
    dropin_dir = UNIT_DIR / f"{unit}.d"
    dropin = dropin_dir / "60-basaltwater-antistatic-admin.conf"
    dropin_content = f"[Service]\nEnvironmentFile={env_file}\n"

    with deployment._open_deployment_lock(root), unit_ownership(str(UNIT_DIR)):
        installed = snapshot_unit_file(str(UNIT_DIR / unit))
        if (installed is None or installed["uid"] != 0 or installed["mode"] & 0o022
                or not deployment._owns_service_unit(root, installed["content"])):
            raise ValueError(f"No managed Antistatic deployment service for {domain}")
        exec_lines = [line.removeprefix("ExecStart=") for line in installed["content"].splitlines()
                      if line.startswith("ExecStart=")]
        command = shlex.split(exec_lines[0]) if len(exec_lines) == 1 else []
        expected_binary = str(Path(root) / ".basaltwater/bin/antistatic-server")
        if not command or command[0] != expected_binary or "-trust-proxy" not in command:
            raise ValueError(f"Unexpected Antistatic service command for {domain}")
        try:
            host = command[command.index("-host") + 1]
            component.port = validate_network_port(int(command[command.index("-port") + 1]), "Antistatic port")
        except (IndexError, ValueError):
            raise ValueError(f"Missing or invalid Antistatic listen address for {domain}") from None
        if host != "127.0.0.1":
            raise ValueError(f"Antistatic admin requires a loopback listener for {domain}")

        if not username and not (env_file.exists() or dropin.exists()):
            return
        _owned_directory(CREDENTIAL_DIR, mode=0o700, private=True)
        _owned_directory(dropin_dir, mode=0o755)
        previous_env = snapshot_unit_file(str(env_file))
        previous_dropin = snapshot_unit_file(str(dropin))
        if previous_env is not None and (previous_env["uid"] != 0 or previous_env["mode"] != 0o600):
            raise ValueError(f"Unsafe Antistatic admin environment file for {domain}")
        if previous_dropin is not None and (previous_dropin["uid"] != 0 or previous_dropin["mode"] & 0o022
                                           or previous_dropin["content"] != dropin_content):
            raise ValueError(f"Conflicting Antistatic admin drop-in for {domain}")
        user_line = f"{USERNAME}={_quote_systemd_environment_value(username)}"
        if password is None:
            lines = previous_env["content"].splitlines() if previous_env is not None else []
            if previous_dropin is None or len(lines) != 2 or lines[0] != user_line:
                raise ValueError(f"Reapply Antistatic admin for {domain} from the setup controller")
            assignment = shlex.split(lines[1])
            if len(assignment) != 1 or not assignment[0].startswith(f"{PASSWORD}="):
                raise ValueError(f"Invalid retained Antistatic admin credential for {domain}")
            password = assignment[0].partition("=")[2]
            if not password:
                raise ValueError(f"Missing retained Antistatic admin password for {domain}")
        env_content = f"{user_line}\n{PASSWORD}={_quote_systemd_environment_value(password)}\n"
        if (previous_env is not None and previous_env["content"] == env_content
                and previous_dropin is not None and _running_admin_matches(unit, username, password)):
            return

        def restart() -> None:
            run(["systemctl", "daemon-reload"])
            run(["systemctl", "restart", unit])
            deployment._poll_health(component)

        try:
            write_text_atomic(str(env_file), env_content)
            if previous_dropin is None:
                write_text_atomic(str(dropin), dropin_content, mode=0o644)
            restart()
            if not _running_admin_matches(unit, username, password):
                raise RuntimeError(f"Antistatic admin settings did not reach the service for {domain}")
        except (Exception, KeyboardInterrupt):
            if previous_dropin is None:
                remove_file_durable(str(dropin))
            if previous_env is None:
                remove_file_durable(str(env_file))
            else:
                write_text_atomic(str(env_file), previous_env["content"])
            restart()
            raise
    print(f"  ✓ Applied Antistatic report admin settings for {domain}")


def configure_deploy_admin(config: SetupConfig) -> None:
    from lib.credentials import get_runtime_credential
    from lib.remote_utils import is_dry_run

    if config.dry_run or is_dry_run():
        return
    validate_deploy_admin(config, allow_retained=True)
    for domain, username in config.deploy_antistatic_admin or []:
        password = get_runtime_credential(config, username, service="antistatic-deploy", origin=domain) if username else ""
        _apply_admin(domain, username, password)
