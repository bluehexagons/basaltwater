"""Install the official GitHub runner on a dedicated Debian 13 x86-64 host."""

from __future__ import annotations

import hashlib
from contextlib import ExitStack, contextmanager
import fcntl
import grp
import json
import os
from pathlib import Path
import platform
import pwd
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
import urllib.request

from lib.atomic_io import (
    _fsync_directory, fsync_tree, read_json_file, remove_file_durable, rename_path_durable,
    write_bytes_atomic, write_json_atomic, write_text_atomic,
)
from lib.config import SetupConfig
from lib.github_runner_config import (
    ACCOUNT, APP, CREDENTIAL_FILES, DATA, GATE, HOME, HOOK, HOOK_DIR, MINIMUM_RUNNER_VERSION, POLICY, SERVICE, TOKEN_FILE,
    runner_target, runner_version_tuple, validate_policy,
    RunnerPaths, installed_instances, repository_instance, runner_paths, runner_repositories,
)
from lib.github_runner_gate import RELEASE_ACTIVATION, RELEASE_RECOVERY
from lib.machine_state import can_manage_system_services
from lib.maintenance_defaults import APT_LOCK_OPTIONS, APT_UPDATE_OPTIONS
from lib.maintenance_systemd import configure_maintenance_timer
from lib.github_runner_registration import RunnerRegistrationError, registration_error_message
from lib.release_management import GitHubReleaseUnavailable, fetch_latest_verified_github_release_asset
from lib.remote_utils import is_dry_run, missing_packages, read_os_release, run
from lib.setup_directories import check_directory_path, directory_fd
from lib.unit_transaction import replace_units, snapshot_unit_file
from lib.setup_rules.github_runner import validate_github_runner_settings
from lib.validation import validate_filesystem_path, validate_runner_registration_token


_RUNNER_APT_PACKAGES = (
    "ca-certificates", "libicu76", "libssl3t64", "libkrb5-3",
    "zlib1g", "liblttng-ust1t64", "libcurl4t64", "libunwind8",
)


def check_runner_platform(config: SetupConfig) -> None:
    validate_github_runner_settings(config)
    release = read_os_release()
    if (release.get("ID") != "debian" or release.get("VERSION_ID") != "13"
            or platform.machine() != "x86_64" or not can_manage_system_services(config.machine_type)):
        raise ValueError("GitHub runner phase 1 requires native Debian 13/Trixie x86-64 with systemd")


def _private_bytes(path: str, limit: int) -> bytes:
    validate_filesystem_path(path, must_exist=True)
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid not in {0, os.geteuid()} or info.st_mode & 0o077 or info.st_size > limit):
            raise ValueError("Runner token must be a private, owned regular file (chmod 600)")
        return stream.read(limit + 1)


def _private_token(path: str) -> bytes:
    return validate_runner_registration_token(_private_bytes(path, 4097).strip())


def _paths(instance: str = "") -> RunnerPaths:
    return runner_paths(instance, app=APP, data=DATA, policy=POLICY, hook_dir=HOOK_DIR, hook=HOOK, service=SERVICE)


def stage_registration_token(source: str, destination: str) -> None:
    """Copy only a bounded one-hour token to the private expiring setup lease."""
    token = _private_token(source)
    os.makedirs(destination, mode=0o700)
    write_bytes_atomic(os.path.join(destination, "token"), token, mode=0o600)


def render_hook(instance: str = "") -> str:
    # A failed pre-job step alone can leave `if: always()` steps runnable.
    # Kill the shell's parent Runner.Worker on *any* error, including Python
    # startup/import errors. The Listener survives to accept the next job.
    return f'''#!/bin/bash
worker=$PPID
trap '/bin/kill -KILL "$worker"' EXIT
trap 'exit 1' HUP INT TERM
set -eu
/usr/bin/python3 -I {GATE}{' --instance ' + instance if instance else ''} --worker "$worker"
trap - EXIT HUP INT TERM
'''


def render_unit(paths: RunnerPaths | None = None) -> str:
    paths = paths or _paths()
    from lib.builds.coordinator import GROUP, LOCK

    queue = LOCK
    APP, DATA, HOME, HOOK = paths.app, paths.data, paths.home, paths.hook
    return f'''# Managed by Basaltwater GitHub runner
[Unit]
Description=GitHub Actions runner
Wants=network-online.target basaltwater-build-capacity.service
After=network-online.target basaltwater-build-capacity.service

[Service]
User={ACCOUNT}
Group={ACCOUNT}
SupplementaryGroups={GROUP}
WorkingDirectory={APP}
Environment=HOME={HOME}
Environment=PATH=/usr/local/bin:/usr/bin:/bin
Environment=ACTIONS_RUNNER_HOOK_JOB_STARTED={HOOK}
ExecStartPre=/usr/bin/python3 -I {GATE} --check{' --instance ' + paths.instance if paths.instance else ''}
ExecStart={APP}/bin/Runner.Listener run --startuptype service
Restart=always
RestartSec=10
TimeoutStopSec=120
KillMode=control-group
OOMPolicy=stop
UMask=0077
NoNewPrivileges=yes
CapabilityBoundingSet=
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
RestrictSUIDSGID=yes
LimitCORE=0
ReadWritePaths={DATA} {queue}

[Install]
WantedBy=multi-user.target
'''


def _directory(path: str, *, uid: int = 0, gid: int = 0, mode: int = 0o755) -> None:
    with directory_fd(path, create=True, mode=mode) as descriptor:
        info = os.fstat(descriptor)
        if info.st_uid != uid or info.st_mode & 0o022:
            # Newly created directories start root-owned. Never seize an
            # unrelated existing directory from an unprivileged owner.
            if info.st_uid != 0:
                raise ValueError(f"Unsafe runner directory: {path}")
        os.fchown(descriptor, uid, gid)
        os.fchmod(descriptor, mode)


def _account() -> pwd.struct_passwd:
    try:
        account = pwd.getpwnam(ACCOUNT)
    except KeyError:
        run(["useradd", "--system", "--user-group", "--home-dir", HOME,
             "--shell", "/usr/sbin/nologin", ACCOUNT])
        account = pwd.getpwnam(ACCOUNT)
    groups = os.getgrouplist(ACCOUNT, account.pw_gid)
    if (account.pw_uid == 0 or account.pw_gid == 0 or grp.getgrgid(account.pw_gid).gr_name != ACCOUNT
            or account.pw_dir != HOME or account.pw_shell != "/usr/sbin/nologin"
            or groups != [account.pw_gid]):
        raise ValueError("Runner account must be dedicated, unprivileged and have no supplementary groups")
    return account


def _prepare_queue() -> None:
    from lib.builds.coordinator import ensure_coordinator

    ensure_coordinator()


def _latest_runner_release() -> tuple[str, str, str]:
    def asset_matches(tag: str, name: str) -> bool:
        if not tag.startswith("v"):
            return False
        try:
            runner_version_tuple(tag[1:])
        except ValueError:
            return False
        return name == f"actions-runner-linux-x64-{tag[1:]}.tar.gz"

    tag, url, digest = fetch_latest_verified_github_release_asset(
        "actions/runner", asset_matches=asset_matches, missing_asset_description="No supported stable Linux runner release",
    )
    version = tag[1:]
    if url != f"https://github.com/actions/runner/releases/download/{tag}/actions-runner-linux-x64-{version}.tar.gz":
        raise ValueError("Unexpected official GitHub runner asset URL")
    return version, url, digest


def _download_release(destination: Path, url: str, expected_digest: str) -> None:
    digest = hashlib.sha256()
    total = 0
    with urllib.request.urlopen(url, timeout=60) as response, destination.open("xb") as stream:
        while chunk := response.read(1024 * 1024):
            total += len(chunk)
            if total > 512 * 1024 * 1024:
                raise ValueError("Runner release exceeds 512 MiB")
            digest.update(chunk)
            stream.write(chunk)
    if digest.hexdigest() != expected_digest:
        raise ValueError("Official GitHub runner release checksum mismatch")


def _check_candidate_runner(application: Path, version: str) -> None:
    listener = application / "bin/Runner.Listener"
    worker = application / "bin/Runner.Worker"
    if not listener.is_file() or not worker.is_file():
        raise ValueError("Staged GitHub runner is missing its listener or worker")
    account = pwd.getpwnam(ACCOUNT)
    # Even --version opens a log. Keep the staged application root-owned and
    # discard the probe's diagnostics before publishing the release.
    with tempfile.TemporaryDirectory(prefix="basaltwater-runner-diag-", dir="/run") as diagnostics:
        os.chown(diagnostics, account.pw_uid, account.pw_gid)
        link = application / "_diag"
        link.symlink_to(diagnostics)
        try:
            result = run(["/usr/sbin/runuser", "-u", ACCOUNT, "--", str(listener), "--version"],
                         cwd=str(application), env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent"},
                         capture_output=True, timeout=30)
        finally:
            link.unlink()
    if result.stdout.strip() != version:
        raise ValueError(f"Staged GitHub runner did not report the expected version {version}")


def _extract_release(archive: Path, destination: Path) -> None:
    total = 0
    links: list[tarfile.TarInfo] = []
    directories: set[Path] = set()
    # Scheduled updates pass the staging directory itself. First installs
    # extract into a new child so the completed tree can be renamed into place.
    destination.mkdir(mode=0o755, exist_ok=True)
    destination.chmod(0o755)
    with tarfile.open(archive, "r:gz") as source:
        for index, member in enumerate(source):
            if member.isdir() and member.name in {".", "./"}:
                continue
            parts = Path(member.name).parts
            total += member.size
            if (not parts or member.name.startswith("/") or ".." in parts
                    or not (member.isfile() or member.isdir() or member.issym())
                    or total > 1536 * 1024 * 1024 or index >= 50000):
                raise ValueError("Unsafe runner release archive")
            # A release may omit directory entries. The unprivileged listener
            # needs to traverse every parent even when setup has umask 0077.
            directory = destination
            for part in (parts if member.isdir() else parts[:-1]):
                directory /= part
                if directory not in directories:
                    directory.mkdir(mode=0o755)
                    directory.chmod(0o755)
                    directories.add(directory)
            if member.issym():
                links.append(member)
            elif member.isfile():
                target = directory / parts[-1]
                with source.extractfile(member) as incoming, target.open("xb") as outgoing:
                    shutil.copyfileobj(incoming, outgoing)
                target.chmod(0o755 if member.mode & 0o111 else 0o644)
    # Publish links last so archive extraction can never traverse one. Only
    # links to existing regular release content are needed by Node's tools.
    root = destination.resolve()
    for member in links:
        target = destination / member.name
        source = (target.parent / member.linkname).resolve()
        if (Path(member.linkname).is_absolute() or not source.is_relative_to(root)
                or not source.exists() or target.exists() or target.is_symlink()
                or not target.parent.resolve().is_relative_to(root)):
            raise ValueError("Unsafe runner release symlink")
        target.symlink_to(member.linkname)


def _register(application: Path, policy: dict, token: bytes, account: pwd.struct_passwd,
              paths: RunnerPaths | None = None) -> None:
    """Run configuration unprivileged in a disposable tree; keep the release immutable."""
    paths = paths or _paths()
    DATA, HOME = paths.data, paths.home
    with (tempfile.TemporaryDirectory(prefix="registration-", dir=DATA) as temporary,
          tempfile.TemporaryDirectory(prefix="basaltwater-runner-diag-", dir="/run") as diagnostics):
        registration = Path(temporary)
        shutil.copytree(application, registration, dirs_exist_ok=True, symlinks=True,
                        ignore=shutil.ignore_patterns(*CREDENTIAL_FILES, "_diag", ".env", ".path", "instances"))
        # Vendor diagnostics must also remain volatile, even on failure.
        os.chown(diagnostics, account.pw_uid, account.pw_gid)
        (registration / "_diag").symlink_to(diagnostics)
        # Chown only our pristine tree, before executing any account-owned code.
        for current, directories, files in os.walk(registration):
            for name in (*directories, *files):
                os.chown(Path(current) / name, account.pw_uid, account.pw_gid, follow_symlinks=False)
        os.chown(registration, account.pw_uid, account.pw_gid)
        # Runner CommandSettings consumes and clears this input:
        # actions/runner v2.338.0 src/Runner.Listener/CommandSettings.cs.
        environment = {"PATH": "/usr/bin:/bin", "HOME": HOME, "ACTIONS_RUNNER_INPUT_TOKEN": token.decode("ascii")}
        # Token travels only in this short-lived process's environment, never
        # argv, source, logs, saved setup or a systemd EnvironmentFile.
        try:
            # Debian installs runuser outside the restricted child PATH.
            command = ["/usr/sbin/runuser", "-u", ACCOUNT, "--", str(registration / "config.sh"),
                 "--unattended", "--url", "https://github.com/" + runner_target(policy),
                 "--name", "basaltwater-" + os.uname().nodename,
                 "--work", DATA + "/work", "--disableupdate", "--replace",
                 "--labels", ",".join(policy["labels"])]
            if policy.get("runner_group"):
                command.extend(["--runnergroup", policy["runner_group"]])
            result = run(command, cwd=temporary, env=environment, check=False,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180)
            if result.returncode != 0:
                raise RunnerRegistrationError("configure")
        except (subprocess.TimeoutExpired, TimeoutError):
            raise RunnerRegistrationError("timeout") from None
        except (OSError, subprocess.SubprocessError):
            raise RunnerRegistrationError("start") from None
        generated = {}
        try:
            for name in CREDENTIAL_FILES:
                descriptor = os.open(registration / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(descriptor, "rb") as stream:
                    info = os.fstat(stream.fileno())
                    content = stream.read(64 * 1024 + 1)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not content or len(content) > 64 * 1024:
                    raise ValueError("Invalid generated runner credential file")
                generated[name] = content
        except (OSError, ValueError):
            raise RunnerRegistrationError("credentials") from None
        for name, content in generated.items():
            write_bytes_atomic(str(application / name), content, uid=0, gid=account.pw_gid, mode=0o640)


@contextmanager
def runner_lock():
    """Serialize setup and panel registration; never queue a secret request."""
    _directory(HOOK_DIR)
    with directory_fd(HOOK_DIR) as directory:
        descriptor = os.open("registration.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                             0o600, dir_fd=directory)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1 or info.st_mode & 0o077:
            raise ValueError("Unsafe runner registration lock")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Runner setup or registration is already running") from None
        yield
    finally:
        os.close(descriptor)


def _register_pending(policy: dict, token: bytes, account: pwd.struct_passwd,
                      paths: RunnerPaths | None = None) -> None:
    resolved = paths or _paths()
    APP, POLICY, SERVICE = resolved.app, resolved.policy, resolved.service
    if policy["registration"] != "pending":
        raise ValueError("Runner is already registered")
    if any(os.path.lexists(os.path.join(APP, name)) for name in CREDENTIAL_FILES):
        raise ValueError("Partial runner registration requires recovery; see runner guide")
    if paths:
        _register(Path(APP), policy, token, account, paths)
    else:
        _register(Path(APP), policy, token, account)
    policy = policy | {"registration": "registered"}
    write_json_atomic(POLICY, policy, mode=0o644)
    try:
        replace_units({SERVICE: render_unit(paths)}, activate=(SERVICE,))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        raise RunnerRegistrationError("activate") from None


def register_pending_runner(token: bytes, instance: str = "") -> None:
    """Fixed privileged operation: register only the installed pending policy."""
    from lib.github_runner_gate import check_installation

    validate_runner_registration_token(token)
    with runner_lock():
        try:
            policy = check_installation(require_registration=False, **({"instance": instance} if instance else {}))
        except (OSError, ValueError):
            raise RunnerRegistrationError("installation") from None
        if not instance and (policy["registration"] != "pending" or not policy.get("enabled", True)):
            for candidate in installed_instances(HOOK_DIR):
                candidate_policy = check_installation(require_registration=False, instance=candidate)
                if candidate_policy["registration"] == "pending" and candidate_policy.get("enabled", True):
                    policy, instance = candidate_policy, candidate
                    break
        if not policy.get("enabled", True):
            raise ValueError("Runner was removed from the configured repositories")
        account = _account()
        if instance:
            _register_pending(policy, token, account, _paths(instance))
        else:
            _register_pending(policy, token, account)


def _installed_policy(path: str) -> dict | None:
    """Inspect older saved policies for replacement, never for job admission."""
    try:
        return validate_policy(read_json_file(path, max_bytes=16 * 1024), allow_outdated=True)
    except FileNotFoundError:
        return None


def _release_marker(paths: RunnerPaths) -> Path | None:
    for name in (RELEASE_RECOVERY, RELEASE_ACTIVATION):
        marker = Path(paths.hook_dir, name)
        if os.path.lexists(marker):
            return marker
    return None


@contextmanager
def _replace_runner_release(application: Path, previous: dict, paths: RunnerPaths, *, restart: bool = False):
    """Replace release entries while preserving registration and nested instances.

    Keep a private journal through publication and any required listener start.
    Ordinary failures restore the prior release and running state. Process
    death or failed restoration retains the journal and backup.
    """
    entries = sorted(path.name for path in application.iterdir())
    reserved = {*CREDENTIAL_FILES, ".env", ".path", "_diag", "instances"}
    if (set(entries) & reserved or any(name.startswith(".basaltwater-") for name in entries)
            or not all((application / "bin" / name).is_file() for name in ("Runner.Listener", "Runner.Worker"))):
        raise ValueError("Runner release contains unexpected state or lacks its executables")
    # Keep both staging and backup on the application's filesystem. /opt and
    # /var/lib can be separate mounts; release publication relies on rename.
    backup = Path(tempfile.mkdtemp(prefix=".basaltwater-release-recovery-", dir=paths.app))
    saved_application = backup / "application"
    saved_application.mkdir(mode=0o700)
    marker = os.path.join(paths.hook_dir, RELEASE_RECOVERY)
    activation = os.path.join(paths.hook_dir, RELEASE_ACTIVATION)
    changed: list[tuple[str, bool]] = []
    starting = False
    write_json_atomic(str(backup / "policy.json"), previous, mode=0o600)
    _fsync_directory(paths.app)
    write_json_atomic(marker, {"backup_dir": str(backup), "entries": entries, "was_active": restart,
                              "previous_entries": [name for name in entries if os.path.lexists(Path(paths.app, name))]}, mode=0o600)
    try:
        run(["systemctl", "stop", paths.service], timeout=120)
        for name in entries:
            destination = Path(paths.app, name)
            existed = os.path.lexists(destination)
            changed.append((name, existed))
            if existed:
                rename_path_durable(str(destination), str(saved_application / name))
            rename_path_durable(str(application / name), str(destination))
        yield
        if restart:
            starting = True
            rename_path_durable(marker, activation)
            _start_verified_runner(paths.service)
    except BaseException:
        try:
            if starting:
                if os.path.lexists(activation):
                    rename_path_durable(activation, marker)
                run(["systemctl", "stop", paths.service], timeout=120)
                stopped = _legacy_runner_state(paths.service)
                if stopped["ActiveState"] not in _STOPPED or stopped.get("MainPID") != "0":
                    raise RuntimeError(f"Could not confirm {paths.service} stopped for release rollback")
            for name, existed in reversed(changed):
                destination = Path(paths.app, name)
                saved = saved_application / name
                # A durable rename can raise after moving the entry. Inspect
                # both paths before restoring it instead of relying on a flag.
                if os.path.lexists(destination) and not os.path.lexists(application / name):
                    rename_path_durable(str(destination), str(application / name))
                if os.path.lexists(saved):
                    rename_path_durable(str(saved), str(destination))
                elif existed and not os.path.lexists(destination):
                    raise RuntimeError("Previous runner release entry is unavailable")
            write_json_atomic(paths.policy, previous, mode=0o644)
            if restart:
                rename_path_durable(marker, activation)
                _start_verified_runner(paths.service)
            remove_file_durable(activation if restart else marker)
        except BaseException as exc:
            retained = activation if os.path.lexists(activation) else marker
            raise RuntimeError(f"Runner release recovery required; inspect {retained} and {backup}") from exc
        shutil.rmtree(backup)
        raise
    else:
        remove_file_durable(activation if restart else marker)
        shutil.rmtree(backup)


def _setup_runner(policy: dict, token: bytes | None, paths: RunnerPaths | None = None,
                  *, release: Path | None = None, dependencies: bool = True) -> None:
    resolved = paths or _paths()
    APP, DATA, HOME = resolved.app, resolved.data, resolved.home
    HOOK_DIR, HOOK, POLICY, SERVICE = resolved.hook_dir, resolved.hook, resolved.policy, resolved.service
    for path in (APP, DATA, HOOK_DIR, os.path.dirname(POLICY)):
        check_directory_path(path)
    if recovery := _release_marker(resolved):
        raise RuntimeError(f"Runner release recovery required; inspect {recovery} before retrying setup")
    previous = _installed_policy(POLICY)
    replacement = bool(previous and (runner_target(previous).lower() != runner_target(policy).lower()
                     or bool(previous.get("organization")) != bool(policy.get("organization"))
                     or previous.get("runner_group", "") != policy.get("runner_group", "")
                     or previous["labels"] != policy["labels"]))
    if previous is None and os.path.lexists(APP):
        raise ValueError("Unmanaged or interrupted runner installation exists; see runner recovery")
    policy["registration"] = previous["registration"] if previous else "pending"
    if previous:
        if replacement or previous["registration"] == "pending":
            credentials = [Path(APP, name) for name in CREDENTIAL_FILES if os.path.lexists(Path(APP, name))]
            if credentials:
                run(["systemctl", "stop", SERVICE], timeout=120)
                recovery = tempfile.mkdtemp(prefix="retired-registration-", dir=DATA)
                os.chmod(recovery, 0o700)
                write_json_atomic(os.path.join(recovery, "policy.json"), previous, mode=0o600)
                for path in credentials:
                    os.replace(path, Path(recovery, path.name))
                print("  Retired previous runner credentials; remove its old entry in GitHub Settings → Actions → Runners.")
            policy["registration"] = "pending"
            # Validate the unchanged application against its credential-free state.
            previous = previous | {"registration": "pending"}
            write_json_atomic(POLICY, previous, mode=0o644)
        from lib.github_runner_gate import check_installation

        check_installation(require_registration=False, allow_outdated=True,
                           **({"instance": resolved.instance} if resolved.instance else {}))
    account = _account()
    _directory(DATA)
    _directory(HOME, uid=account.pw_uid, gid=account.pw_gid, mode=0o700)
    _directory(DATA + "/work", uid=account.pw_uid, gid=account.pw_gid, mode=0o700)
    _directory(DATA + "/diag", uid=account.pw_uid, gid=account.pw_gid, mode=0o700)
    # Only this telemetry subdirectory is readable by the panel account.
    _directory(DATA + "/telemetry", uid=account.pw_uid, gid=account.pw_gid)
    _directory(HOOK_DIR)
    _prepare_queue()
    if dependencies:
        missing = missing_packages(_RUNNER_APT_PACKAGES)
        if missing:
            run(["apt-get", *APT_LOCK_OPTIONS, *APT_UPDATE_OPTIONS, "update"])
            run(["apt-get", *APT_LOCK_OPTIONS, "install", "-y", "--no-install-recommends", *missing])
    with ExitStack() as publication:
        if previous is None or previous["runner_version"] != policy["runner_version"]:
            temporary = publication.enter_context(tempfile.TemporaryDirectory(
                prefix=".github-runner-", dir=APP if previous else "/opt",
            ))
            staging = Path(temporary)
            staging.chmod(0o755)
            if release is None:
                raise ValueError("The selected GitHub runner release was not staged")
            application = staging / "app"
            _extract_release(release, application)
            _check_candidate_runner(application, policy["runner_version"])
            if previous is None:
                os.symlink(DATA + "/diag", application / "_diag")
                write_text_atomic(str(application / ".env"), "", mode=0o644)
                write_text_atomic(str(application / ".path"), "/usr/local/bin:/usr/bin:/bin", mode=0o644)
            fsync_tree(str(application))
            if previous is None:
                rename_path_durable(str(application), APP)
            else:
                publication.enter_context(_replace_runner_release(application, previous, resolved))
        else:
            run(["systemctl", "stop", SERVICE], timeout=120)
        hook_content = render_hook(resolved.instance)
        hook_current = False
        if os.path.isfile(HOOK) and not os.path.islink(HOOK):
            try:
                if stat.S_IMODE(os.stat(HOOK).st_mode) == 0o755:
                    with open(HOOK, "r", encoding="utf-8") as existing_hook:
                        hook_current = existing_hook.read() == hook_content
            except OSError:
                hook_current = False
        if not hook_current:
            write_text_atomic(HOOK, hook_content, mode=0o755)
        write_json_atomic(POLICY, policy, mode=0o644)
    registered = policy["registration"] == "registered"
    replace_units({SERVICE: render_unit(paths)}, activate=(SERVICE,) if registered else ())
    if not registered:
        run(["systemctl", "disable", "--now", SERVICE], timeout=120)
        if token is not None:
            try:
                _register_pending(policy, token, account, paths)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                print(f"  Warning: {registration_error_message(exc)} Setup will continue.")
        else:
            print("  ✓ Runner installed: Pending registration (service disabled)")


def _prepare_runner_release(desired: dict[str, dict], lease: ExitStack) -> Path | None:
    """Resolve every instance before changing any registrations or services."""
    from lib.github_runner_gate import check_installation

    installed = {instance: _installed_policy(_paths(instance).policy) for instance in desired}
    try:
        version, url, digest = _latest_runner_release()
    except GitHubReleaseUnavailable as exc:
        for instance, previous in installed.items():
            if previous is None:
                raise
            runner_version_tuple(previous["runner_version"])
            check_installation(require_registration=False, instance=instance)
            desired[instance]["runner_version"] = previous["runner_version"]
        print(f"  Warning: {exc}. Keeping installed GitHub runner versions and deferring the update.")
        return None

    target = runner_version_tuple(version)
    download = False
    for instance, previous in installed.items():
        if previous and runner_version_tuple(previous["runner_version"], allow_outdated=True) > target:
            # A scheduled update can be newer than the controller's cached page.
            check_installation(require_registration=False, instance=instance)
            desired[instance]["runner_version"] = previous["runner_version"]
            print(f"  Keeping installed GitHub runner {previous['runner_version']} because the release check selected older {version}")
            continue
        if previous is None or previous["runner_version"] != version:
            download = True
        desired[instance]["runner_version"] = version
    if not download:
        return None
    staging = lease.enter_context(tempfile.TemporaryDirectory(prefix=".github-runner-release-", dir="/opt"))
    release = Path(staging) / "runner.tar.gz"
    _download_release(release, url, digest)
    return release


def _setup_github_runner(config: SetupConfig) -> None:
    check_runner_platform(config)
    policies = [validate_policy(dict(schema=1, repository=repository, organization=config.ci_organization,
                                  runner_group=config.ci_runner_group,
                                  allowed_users=list(dict.fromkeys(user.lower() for user in config.ci_allowed_users or [])),
                                  labels=list(dict.fromkeys(config.ci_labels or [])), runner_version=MINIMUM_RUNNER_VERSION))
                for repository in runner_repositories(config) or [""]]
    if is_dry_run():
        print(f"  [DRY-RUN] Latest supported stable GitHub runner for {', '.join(map(runner_target, policies))}; one job at a time")
        return
    tokens = {}
    if config.ci_registration_payload:
        payload = TOKEN_FILE if len(policies) == 1 else str(Path(TOKEN_FILE).with_name("tokens.json"))
        try:
            if len(policies) == 1:
                tokens[runner_target(policies[0]).lower()] = _private_token(payload)
            else:
                bundle = json.loads(_private_bytes(payload, 100 * 1024))
                targets = {runner_target(policy).lower() for policy in policies}
                if not isinstance(bundle, dict) or not set(bundle) <= targets or any(not isinstance(v, str) for v in bundle.values()):
                    raise ValueError("Invalid token bundle")
                tokens = {key: validate_runner_registration_token(value.encode("ascii")) for key, value in bundle.items()}
        except (OSError, ValueError):
            print("  Warning: Unusable runner registration token; continuing setup with registration deferred.")
        finally:
            Path(payload).unlink(missing_ok=True)
    with runner_lock(), ExitStack() as lease:
        primary = _installed_policy(POLICY)
        primary_target = runner_target(primary).lower() if primary else runner_target(policies[0]).lower()
        existing = installed_instances(HOOK_DIR)
        selected = next((policy for policy in policies if runner_target(policy).lower() == primary_target), None)
        if selected is None and (not policies[0]["repository"] or repository_instance(policies[0]["repository"]) not in existing):
            selected = policies[0]
        desired = {"": selected} if selected is not None else {}
        for policy in policies:
            if policy is not selected:
                desired[repository_instance(policy["repository"])] = policy
        release = _prepare_runner_release(desired, lease)
        if selected is None and primary:
            run(["systemctl", "disable", "--now", SERVICE], timeout=120)
            write_json_atomic(POLICY, primary | {"enabled": False}, mode=0o644)
        for index, (instance, policy) in enumerate(desired.items()):
            if instance:
                for parent in (APP + "/instances", DATA + "/instances", HOOK_DIR + "/instances"):
                    _directory(parent)
            _setup_runner(policy, tokens.get(runner_target(policy).lower()), _paths(instance) if instance else None,
                          release=release, dependencies=index == 0)
        for instance in existing:
            if instance not in desired:
                paths = _paths(instance)
                run(["systemctl", "disable", "--now", paths.service], timeout=120)
                previous = validate_policy(read_json_file(paths.policy, max_bytes=16 * 1024), allow_outdated=True)
                write_json_atomic(paths.policy, previous | {"enabled": False}, mode=0o644)


_LEGACY_GUIDE = "See docs/services/build-systems.md#upgrade-a-legacy-actions-runner."
_STOPPED = {"inactive", "failed"}
_CGROUP_ROOT = Path("/sys/fs/cgroup")


def _legacy_runner_state(service: str) -> dict[str, str]:
    properties = "LoadState,ActiveState,SubState,MainPID,ControlGroup,ReadWritePaths,KillMode,FragmentPath,DropInPaths,NeedDaemonReload"
    try:
        result = run(["systemctl", "show", service, "--property=" + properties, "--no-pager"],
                     check=False, capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"Could not query systemd for legacy GitHub runner {service}. {_LEGACY_GUIDE}") from exc
    if result.returncode != 0:
        raise RuntimeError(f"Could not query systemd for legacy GitHub runner {service} "
                           f"(exit {result.returncode}). {_LEGACY_GUIDE}")
    state = dict(line.split("=", 1) for line in (result.stdout or "").splitlines() if "=" in line)
    load, active = state.get("LoadState", "unknown"), state.get("ActiveState")
    if load not in {"loaded", "not-found"} or not active:
        raise RuntimeError(f"Cannot confirm legacy GitHub runner {service} state "
                           f"(LoadState={load}, ActiveState={active or 'unknown'}). {_LEGACY_GUIDE}")
    return state


def _start_verified_runner(service: str) -> None:
    run(["systemctl", "start", service], timeout=120)
    initial = _legacy_runner_state(service)
    time.sleep(1)
    current = _legacy_runner_state(service)
    pid = initial.get("MainPID", "")
    if (not pid.isascii() or not pid.isdecimal() or int(pid) <= 1 or current.get("MainPID") != pid
            or any(state["ActiveState"] != "active" or state.get("SubState") != "running"
                   for state in (initial, current))):
        raise RuntimeError(f"GitHub runner {service} did not stay running after start")


def _legacy_runner_idle(paths: RunnerPaths, state: dict[str, str]) -> bool:
    group = "/system.slice/" + paths.service
    pid = state.get("MainPID", "")
    if state["ActiveState"] != "active" or state.get("SubState") != "running":
        return False
    if state.get("ControlGroup") != group or not pid.isascii() or not pid.isdecimal() or int(pid) <= 1:
        raise RuntimeError(f"Cannot verify the listener for legacy GitHub runner {paths.service}. {_LEGACY_GUIDE}")
    directory = _CGROUP_ROOT / group.lstrip("/")
    try:
        # An admitted job holds the queue lock. Check for additional processes
        # as well, since a dispatched job can reach the hook before taking it.
        return ((directory / "cgroup.procs").read_text().split() == [pid]
                and not any(directory.glob("*/cgroup.procs"))
                and os.readlink(f"/proc/{pid}/exe") == paths.app + "/bin/Runner.Listener")
    except FileNotFoundError:
        return False  # The observed listener may have exited or restarted.


def _verify_legacy_job_lock(paths: RunnerPaths, state: dict[str, str], unit: Path, queue_path: str) -> None:
    if (state.get("FragmentPath") != str(unit) or state.get("NeedDaemonReload") != "no"
            or state.get("DropInPaths") != "" or state.get("KillMode") != "control-group"
            or queue_path not in state.get("ReadWritePaths", "").split()):
        raise RuntimeError(f"Cannot verify job locking for legacy GitHub runner {paths.service}. {_LEGACY_GUIDE}")
    check_directory_path(paths.hook_dir)
    hook = snapshot_unit_file(paths.hook)
    if (hook is None or hook["uid"] != 0 or hook["mode"] & 0o022 or hook["content"] != render_hook(paths.instance)
            or f"Environment=ACTIONS_RUNNER_HOOK_JOB_STARTED={paths.hook}" not in unit.read_text(encoding="utf-8").splitlines()):
        raise RuntimeError(f"Cannot verify the job admission hook for legacy GitHub runner {paths.service}. {_LEGACY_GUIDE}")


def _stop_idle_legacy_runners(runners: list[RunnerPaths], unit_dir: Path) -> None:
    from lib.builds.coordinator import WAIT_SECONDS

    queue_path = DATA + "/queue.lock"
    try:
        account = pwd.getpwnam(ACCOUNT)
        with directory_fd(DATA) as directory:
            parent = os.fstat(directory)
            if parent.st_uid != 0 or parent.st_mode & 0o022:
                raise ValueError("Legacy runner state directory is writable or not root-owned")
            queue = os.open("queue.lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except (OSError, KeyError, ValueError) as exc:
        raise RuntimeError(f"Cannot open the legacy GitHub runner job lock for automatic upgrade. {_LEGACY_GUIDE}") from exc
    try:
        info = os.fstat(queue)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600
                or (info.st_uid, info.st_gid) != (account.pw_uid, account.pw_gid)):
            raise RuntimeError(f"Unsafe legacy GitHub runner job lock. {_LEGACY_GUIDE}")
        deadline = time.monotonic() + WAIT_SECONDS
        waiting = False
        while True:
            live = [(paths, state) for paths in runners
                    if (state := _legacy_runner_state(paths.service))["ActiveState"] not in _STOPPED]
            if not live:
                return
            for paths, state in live:
                _verify_legacy_job_lock(paths, state, unit_dir / paths.service, queue_path)
            try:
                fcntl.flock(queue, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                try:
                    if all(_legacy_runner_idle(paths, state) for paths, state in live):
                        services = [paths.service for paths, _ in live]
                        print("  Stopping idle legacy GitHub runners: " + ", ".join(services), flush=True)
                        run(["systemctl", "stop", *services], timeout=150)
                        for service in services:
                            state = _legacy_runner_state(service)
                            if state["ActiveState"] not in _STOPPED or state.get("MainPID") != "0":
                                raise RuntimeError(f"Could not confirm legacy GitHub runner {service} stopped. {_LEGACY_GUIDE}")
                        return
                finally:
                    fcntl.flock(queue, fcntl.LOCK_UN)
            if time.monotonic() >= deadline:
                names = ", ".join(paths.service for paths, _ in live)
                raise RuntimeError(f"Legacy GitHub runners are still busy after {WAIT_SECONDS} seconds ({names}). "
                                   f"Retry setup after their jobs finish. {_LEGACY_GUIDE}")
            if not waiting:
                print(f"  Waiting up to {WAIT_SECONDS} seconds for legacy GitHub runner jobs to finish", flush=True)
                waiting = True
            time.sleep(1)
    finally:
        os.close(queue)


def reject_active_legacy_runner(*, stop_idle: bool = False, unit_dir: Path = Path("/etc/systemd/system")) -> None:
    """Keep legacy runner jobs out of runtime replacement."""
    from lib.builds.coordinator import LOCK

    runners = []
    busy = []
    for instance in ("", *installed_instances(HOOK_DIR)):
        paths = _paths(instance)
        unit = unit_dir / paths.service
        if not unit.exists() or LOCK in unit.read_text(encoding="utf-8"):
            continue
        runners.append(paths)
        state = _legacy_runner_state(paths.service)
        if state["ActiveState"] not in _STOPPED:
            busy.append(f"{paths.service} ({state['ActiveState']}/{state.get('SubState', 'unknown')})")
    if busy:
        if stop_idle:
            _stop_idle_legacy_runners(runners, unit_dir)
            return
        raise RuntimeError("Let jobs finish, then stop these legacy GitHub runners before upgrading: "
                           + ", ".join(busy) + f". {_LEGACY_GUIDE}")


def update_github_runners() -> None:
    """Refresh enabled runners when shared capacity is idle."""
    from lib.builds.coordinator import CoordinatorBusy, host_slot
    from lib.github_runner_gate import check_installation

    with runner_lock():
        installed = []
        for instance in ("", *installed_instances(HOOK_DIR)):
            paths = _paths(instance)
            policy = _installed_policy(paths.policy)
            if policy and policy.get("enabled", True):
                if recovery := _release_marker(paths):
                    print(f"GitHub runner {paths.service} requires release recovery; inspect {recovery}")
                    continue
                installed.append((paths, policy))
        if not installed:
            return
        version, url, digest = _latest_runner_release()
        target_version = runner_version_tuple(version)
        upgrades = [(paths, policy) for paths, policy in installed
                    if runner_version_tuple(policy["runner_version"], allow_outdated=True) < target_version]
        if not upgrades:
            return
        with tempfile.TemporaryDirectory(prefix=".github-runner-release-", dir="/opt") as temporary:
            archive = Path(temporary) / "runner.tar.gz"
            _download_release(archive, url, digest)
            first_failed_update: Exception | None = None
            try:
                with host_slot(mark_work=False):
                    for paths, policy in upgrades:
                        check_installation(require_registration=False, allow_outdated=True, instance=paths.instance)
                        with tempfile.TemporaryDirectory(prefix=".github-runner-", dir=paths.app) as staging:
                            application = Path(staging)
                            _extract_release(archive, application)
                            _check_candidate_runner(application, version)
                            fsync_tree(str(application))
                            status = _legacy_runner_state(paths.service)
                            if status["ActiveState"] not in _STOPPED and not _legacy_runner_idle(paths, status):
                                print(f"GitHub runner {paths.service} is busy; retrying on its next update check")
                                continue
                            restart = policy["registration"] == "registered" and status["ActiveState"] == "active"
                            try:
                                with _replace_runner_release(application, policy, paths, restart=restart):
                                    write_json_atomic(paths.policy, policy | {"runner_version": version}, mode=0o644)
                            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
                                if _release_marker(paths):
                                    raise
                                print(f"GitHub runner {paths.service} update failed: {error}")
                                if first_failed_update is None:
                                    first_failed_update = error
                                continue
                        print(f"Updated GitHub runner {paths.service} to {version}")
            except CoordinatorBusy:
                print("GitHub runner update deferred while build capacity is busy or drained")
            if first_failed_update is not None:
                raise first_failed_update


def setup_github_runner(config: SetupConfig) -> None:
    """Drain shared capacity before changing any runner installation."""
    from lib.builds.coordinator import ensure_coordinator, maintenance

    if getattr(config, "disable_github_runner", False):
        if is_dry_run():
            print("  [DRY-RUN] Would drain and disable managed GitHub runners")
            return
        ensure_coordinator()
        with maintenance(), runner_lock():
            for instance in ("", *installed_instances(HOOK_DIR)):
                paths = _paths(instance)
                policy = _installed_policy(paths.policy)
                if policy is not None:
                    from lib.github_runner_gate import check_installation

                    check_installation(require_registration=False, allow_outdated=True, instance=instance)
                    run(["systemctl", "disable", "--now", paths.service], timeout=120)
                    write_json_atomic(paths.policy, policy | {"enabled": False}, mode=0o644)
        return
    if is_dry_run():
        _setup_github_runner(config)
        return
    check_runner_platform(config)
    reject_active_legacy_runner()
    ensure_coordinator()
    with maintenance():
        _setup_github_runner(config)
        if not configure_maintenance_timer(
            service_name="auto-update-github-runner",
            service_desc="Update managed GitHub Actions runners",
            timer_desc="Check for GitHub Actions runner updates",
            script_path="/opt/basaltwater/common/service_tools/auto_update_github_runner.py",
            isolated_python=True,
            schedule="*-*-* 04:30:00",
            randomized_delay="2h",
            check_name="GitHub Actions runner",
            purpose="auto-update",
        ):
            raise RuntimeError("GitHub runner update timer failed verification")
