"""Systemd service creation for deployed applications."""

from __future__ import annotations
from collections.abc import Callable
import shlex
from typing import Optional

from lib.diagnostic_redaction import redact_diagnostic_text
from lib.remote_utils import run
from lib.systemd_values import quote_unit_value
from lib.unit_transaction import remove_units, replace_units
from lib.validation import (
    validate_environment_variable_name,
    validate_filesystem_path,
    validate_no_control_characters,
    validate_systemd_exec_command,
    validate_service_name_uniqueness,
)


SYSTEMD_DIR = "/etc/systemd/system"
RELEASE_CHECK_SECONDS = 120
RELEASE_CHECK_UNIT_PREFIX = "basaltwater-release-check-"
# Default-deny filesystem writes; callers explicitly grant managed persistent
# paths. A release check runs new code too, so it gets the same restrictions.
_SANDBOX = (
    "NoNewPrivileges=true",
    "PrivateTmp=true",
    "PrivateDevices=true",
    "ProtectSystem=strict",
    "ProtectHome=true",
    "ProtectControlGroups=true",
    "ProtectKernelModules=true",
    "ProtectKernelTunables=true",
    "LockPersonality=true",
    "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
    "RestrictSUIDSGID=true",
)


def cleanup_service(service_name: str, *, record_additional_runtime: Callable[[str], None] | None = None) -> None:
    """Remove a service and its timer/path as one recoverable unit operation.
    
    This is the primary cleanup function for systemd services. It automatically
    checks for and cleans up any associated timer or path unit before cleaning
    up the service. Use this for all service cleanup operations.
    
    Args:
        service_name: Base name of the service (without .service/.timer/.path
                      extension). If the service has a timer (service_name.timer)
                      or a path activator (service_name.path), they are detected
                      and cleaned up as well.
        record_additional_runtime: See remove_units for the recovery callback.
    
    Examples:
        # Cleans up myapp.service plus myapp.timer/myapp.path if present
        cleanup_service("myapp")
        
        # Cleans up just the timer
        cleanup_service("myapp-update")
    """
    validate_service_name_uniqueness(service_name, [])
    remove_units(
        (f"{service_name}.timer", f"{service_name}.path", f"{service_name}.service"),
        unit_dir=SYSTEMD_DIR, record_additional_runtime=record_additional_runtime,
    )


def _systemd_environment_line(key: str, value: str) -> str:
    """Render a validated environment value for a systemd unit line."""
    validate_environment_variable_name(key)
    validate_no_control_characters(value, f"systemd environment value for {key}")
    return f"Environment={quote_unit_value(f'{key}={value}')}"


def generate_managed_service(name: str, exec_start: str, working_dir: str,
                             web_user: str = "www-data", web_group: str = "www-data",
                             env_file: Optional[str] = None,
                             description: Optional[str] = None,
                             runtime_env: Optional[dict[str, str]] = None,
                             writable_paths: Optional[list[str]] = None) -> str:
    """Generate a hardened systemd unit for a manifest service component.

    This makes no assumptions about the
    runtime: the component supplies its own ExecStart (a binary path or full
    command) and reads its configuration (including which port to bind) from
    ``env_file`` or ``runtime_env``. basaltwater only needs the port for the
    nginx upstream.
    """
    validate_no_control_characters(name, "systemd service name")
    validate_systemd_exec_command(exec_start)
    validate_filesystem_path(working_dir, must_exist=False)
    validate_no_control_characters(web_user, "systemd service user")
    validate_no_control_characters(web_group, "systemd service group")
    if env_file:
        validate_filesystem_path(env_file, must_exist=False)
    if description:
        validate_no_control_characters(description, "systemd service description")
    for path in writable_paths or []:
        validate_filesystem_path(path, must_exist=False)

    lines = [
        "[Unit]",
        f"Description={description or f'basaltwater managed service: {name}'}",
        "After=network.target",
        "",
        "[Service]",
        "Type=simple",
        f"User={web_user}",
        f"Group={web_group}",
        f"WorkingDirectory={working_dir}",
    ]
    if env_file:
        lines.append(f"EnvironmentFile={env_file}")
    for key, value in (runtime_env or {}).items():
        lines.append(_systemd_environment_line(key, value))
    for path in writable_paths or []:
        lines.append(f"ReadWritePaths={path}")
    lines += [
        f"ExecStart={exec_start}",
        "Restart=always",
        "RestartSec=5",
        *_SANDBOX,
        "",
        "[Install]",
        "WantedBy=multi-user.target",
        "",
    ]
    return "\n".join(lines)


def _install_and_start_unit(service_name: str, unit_content: str) -> None:
    """Write a unit file, (re)load, enable, restart, and verify it is active."""
    unit = f"{service_name}.service"
    replace_units({unit: unit_content}, activate=(unit,), unit_dir=SYSTEMD_DIR)
    print(f"  ✓ {service_name} is running")


def create_managed_service(service_name: str, exec_start: str, working_dir: str,
                           web_user: str, web_group: str,
                           env_file: Optional[str] = None,
                           description: Optional[str] = None,
                           runtime_env: Optional[dict[str, str]] = None,
                           writable_paths: Optional[list[str]] = None) -> None:
    """Create, enable, and start a manifest-defined systemd service."""
    unit_content = generate_managed_service(
        service_name, exec_start, working_dir, web_user, web_group, env_file,
        description, runtime_env, writable_paths
    )
    _install_and_start_unit(service_name, unit_content)


def run_release_check(service_name: str, command: str, working_dir: str, user: str,
                      runtime_env: Optional[dict[str, str]] = None) -> None:
    """Run a release's own check as its service user, or raise RuntimeError.

    The check gets the service's sandbox and public environment, but neither
    its secrets nor its writable paths. Output goes to the journal, because a
    selected-builder activation has no console to print it on.
    """
    validate_no_control_characters(service_name, "systemd service name")
    validate_systemd_exec_command(command)
    validate_filesystem_path(working_dir, must_exist=False)
    unit = RELEASE_CHECK_UNIT_PREFIX + service_name
    argv = [
        "/usr/bin/systemd-run", "--no-ask-password", "--quiet", "--wait", "--collect",
        f"--unit={unit}", f"--uid={user}", f"--gid={user}", f"--working-directory={working_dir}",
        "--property=Type=exec", f"--property=RuntimeMaxSec={RELEASE_CHECK_SECONDS}",
        "--property=TimeoutStopSec=5", *(f"--property={item}" for item in _SANDBOX),
    ]
    for key, value in (runtime_env or {}).items():
        validate_environment_variable_name(key)
        validate_no_control_characters(value, f"systemd environment value for {key}")
        argv.append(f"--setenv={key}={value}")
    result = run([*argv, "--", *shlex.split(command)], check=False, capture_output=True,
                 timeout=RELEASE_CHECK_SECONDS + 30)
    if result.returncode == 0:
        return
    log = run(["/usr/bin/journalctl", f"--unit={unit}.service", "--since=-3min", "--lines=20",
               "--output=cat", "--no-pager"],
              check=False, capture_output=True, timeout=30)
    for line in redact_diagnostic_text(f"{result.stderr or ''}\n{log.stdout or ''}").splitlines():
        if line.strip():
            print(f"    {line}")
    raise RuntimeError(
        f"Release check for {service_name} failed (exit status {result.returncode}, limit "
        f"{RELEASE_CHECK_SECONDS} seconds). Its output: journalctl -u {unit}"
    )
