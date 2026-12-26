"""Optional Debian-native hosting step; plugin composition is owned elsewhere."""

from __future__ import annotations

from dataclasses import asdict
import os
from pathlib import Path
import pwd
import shutil
import tempfile
import time

from lib.atomic_io import write_bytes_atomic, write_json_atomic
from lib.config import SetupConfig
from lib.headscale.backup import upgrade_headscale, validate_upgrade
from lib.headscale.config import validate_headscale_settings
from lib.headscale.server import (
    INSTALL_VERSION, REVIEWED_SHA256, Release, ServerPaths, configtest, health, install_deb,
    installed_version, is_managed_site, load_manifest, manifest_for, preflight, private_directory, publish_config,
    regular_bytes, relay_update, render_config, render_nginx, require_capabilities,
    runtime_operation, stopped, verify_package,
)
from lib.operation_state import OperationStateStore
from lib.remote_utils import is_dry_run, run
from web.headscale_public_dns_steps import certificate_credentials
from web.ssl_steps import obtain_letsencrypt_certificate, setup_certificate_renewal


def _nginx_publish(content: str, paths: ServerPaths) -> None:
    """Called under the shared Nginx lock, preserving every unrelated file."""
    old = regular_bytes(paths.nginx) if paths.nginx.exists() else None
    try:
        write_bytes_atomic(str(paths.nginx), content.encode(), mode=0o644)
        run(["nginx", "-t"], capture_output=True)
        run(["systemctl", "reload", "nginx"])
    except BaseException:
        if old is None:
            paths.nginx.unlink(missing_ok=True)
        else:
            write_bytes_atomic(str(paths.nginx), old, mode=0o644)
        run(["nginx", "-t"], capture_output=True)
        run(["systemctl", "reload", "nginx"])
        raise


def _nginx_withdraw(paths: ServerPaths) -> None:
    paths.nginx.unlink(missing_ok=True)
    run(["nginx", "-t"], capture_output=True)
    run(["systemctl", "reload", "nginx"])


def _reviewed_releases() -> dict[str, Release]:
    architecture = run(["dpkg", "--print-architecture"], capture_output=True).stdout.strip()
    releases = {version: Release(version, architecture, digests[architecture])
                for version, digests in REVIEWED_SHA256.items() if architecture in digests}
    if INSTALL_VERSION not in releases:
        raise ValueError("Headscale official native packages support amd64 and arm64")
    return releases


def _download_package(package: Path, version: str = INSTALL_VERSION) -> Release:
    release = _reviewed_releases()[version]
    run(["curl", "--fail", "--location", "--proto", "=https", "--tlsv1.2",
         "--output", str(package), release.url], capture_output=True, timeout=300)
    verify_package(package, release)
    return release


def _obtain_first_certificate(config: SetupConfig, paths: ServerPaths) -> None:
    domain = str(config.headscale_domain)
    try:
        _nginx_publish(render_nginx(domain, tls=False), paths)
        for port in ("80/tcp", "443/tcp", "3478/udp"):
            run(["ufw", "allow", port])
        if not obtain_letsencrypt_certificate([domain], config.ssl_email,
                                              dns_credentials=certificate_credentials(config)):
            raise RuntimeError(f"No trusted certificate for {domain}, so Headscale was not installed. "
                               "Correct the problem reported above, then rerun the same setup command")
    finally:
        _nginx_withdraw(paths)


def _upgrade(version: str, paths: ServerPaths) -> None:
    """Install the reviewed version, or return to the working one with its database."""
    releases = _reviewed_releases()
    current, target = releases[version], releases[INSTALL_VERSION]
    validate_upgrade(current, target, reviewed_releases=list(releases.values()))
    snapshots = paths.private / "before-upgrade"
    private_directory(snapshots)
    with tempfile.TemporaryDirectory(prefix="headscale-upgrade-") as download:
        packages = [Path(download) / f"{name}.deb" for name in ("target", "recovery")]
        for package, release in zip(packages, (target, current)):
            _download_package(package, release.version)
        run(["systemctl", "stop", "headscale"])
        try:
            upgrade_headscale(packages[0], packages[1], snapshots / f"{version}-{int(time.time())}",
                              current=current, target=target, reviewed_releases=list(releases.values()), paths=paths)
        except BaseException:
            if installed_version() == version:
                run(["systemctl", "start", "headscale"])
            raise
    for old in sorted(snapshots.iterdir(), key=lambda path: path.stat().st_mtime)[:-2]:
        shutil.rmtree(old)
    print(f"  ✓ Headscale upgraded from {version} to {INSTALL_VERSION}")


def configure_headscale(config: SetupConfig) -> None:
    """None is inert; False stops/disables preserving identity and binding."""
    if config.headscale is None:
        return
    validate_headscale_settings(config, complete=True)
    if config.dry_run or is_dry_run():
        print("  [DRY-RUN] Would reconcile native Headscale hosting")
        return
    require_capabilities(firewall=config.headscale)
    paths = ServerPaths()
    if config.headscale is False:
        if load_manifest(paths) is None:
            raise ValueError("Refusing to disable unmanaged Headscale; explicit adoption required")
        with runtime_operation(paths, "headscale-disable"):
            run(["systemctl", "stop", "headscale"])
            stopped()
            run(["systemctl", "disable", "headscale"])
        return
    # Existing server setup owns Nginx and Certbot installation. Check before
    # package mutation; do not replace an unrelated web server or its defaults.
    run(["systemctl", "is-active", "--quiet", "nginx"], capture_output=True)
    firewall = run(["ufw", "status"], capture_output=True)
    if "Status: active" not in firewall.stdout:
        raise RuntimeError("Activate the project firewall before Headscale hosting")
    managed = preflight(config, paths)
    nginx_store = OperationStateStore(str(paths.nginx.parent.parent / ".basaltwater-nginx-operation.json"))
    with nginx_store.ownership(), tempfile.TemporaryDirectory(prefix="headscale-package-") as download:
        if nginx_store.load() is not None:
            raise RuntimeError("Unfinished Nginx operation requires recovery")
        if managed is None:
            # These depend on the network, DNS and router. Finish them while
            # nothing is installed, so a failure only needs a rerun.
            package = Path(download) / "headscale.deb"
            release = _download_package(package)
            _obtain_first_certificate(config, paths)
        elif managed.version != INSTALL_VERSION:
            if config.headscale_upgrade:
                _upgrade(managed.version, paths)
            else:
                print(f"  ⚠ Headscale {managed.version} still works. Patch with --headscale-upgrade to install {INSTALL_VERSION}")
        with runtime_operation(paths, "headscale-configure"):
            existing = preflight(config, paths)
            if existing:
                # Preserve policy, keys and verified DNS settings on ordinary reruns.
                domain = str(config.headscale_domain)
                site = regular_bytes(paths.nginx)
                if site != render_nginx(domain).encode() and is_managed_site(site, domain):
                    _nginx_publish(render_nginx(domain), paths)
                    print("  ✓ Control site updated")
                updated = relay_update(config, paths)
                if updated is not None:
                    publish_config(updated, paths, gid=pwd.getpwnam("headscale").pw_gid)
                    print("  ✓ Relay addresses updated")
                    return
                configtest(paths.config)
                run(["systemctl", "enable", "headscale"])
                run(["systemctl", "start", "headscale"])
                health(paths)
                return
            install_deb(package, release)
            account = pwd.getpwnam("headscale")
            private_directory(paths.etc, gid=account.pw_gid, mode=0o750)
            private_directory(paths.data, uid=account.pw_uid, gid=account.pw_gid)
            write_json_atomic(str(paths.etc / "policy.hujson"), {
                "acls": [{"action": "accept", "src": ["*"], "dst": ["*:*"]}],
            }, mode=0o640, uid=0, gid=account.pw_gid)
            content = render_config(config, paths)
            # Remove the package's unactivated default, so failed first setup
            # cannot restart it as a purported previous working configuration.
            paths.config.unlink(missing_ok=True)
            with tempfile.TemporaryDirectory(prefix=".candidate-", dir=paths.etc) as temporary:
                candidate = Path(temporary) / "config.yaml"
                write_bytes_atomic(str(candidate), content.encode())
                configtest(candidate)
            for key in ("noise_private.key", "derp_server_private.key"):
                path = paths.data / key
                if path.exists():
                    regular_bytes(path)
                    os.chown(path, account.pw_uid, account.pw_gid, follow_symlinks=False)
                    os.chmod(path, 0o600, follow_symlinks=False)
            try:
                setup_certificate_renewal()
                _nginx_publish(render_nginx(str(config.headscale_domain)), paths)
                publish_config(content, paths, gid=account.pw_gid)
                write_json_atomic(str(paths.manifest), asdict(manifest_for(config, release.version)))
            except BaseException:
                # Activation can succeed before manifest publication fails.
                # Keep this fresh installation inert across reboot/recovery.
                try:
                    run(["systemctl", "mask", "headscale.service"])
                finally:
                    run(["systemctl", "stop", "headscale"])
                    stopped()
                _nginx_withdraw(paths)
                raise
