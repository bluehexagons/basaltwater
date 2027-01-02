"""Configure the shared HTTPS host used by internal sites and Godot exports."""

from __future__ import annotations

import hashlib
import html
import ipaddress
import json
import os
import pwd
import secrets
import shlex
import socket
import stat
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from common.agent_steps import install_managed_agent_skills
from lib.agent.skill_bundles import BASE_AGENT_SKILL_NAMES
from lib.atomic_io import _fsync_directory, exchange_paths, fsync_tree, write_text_atomic
from lib.command_results import command_error
from lib.config import GODOT_WEB_HTTPS_PORT
from lib.headscale import machine_certificate
from lib.nginx_config import certificate_key_matches, certificate_matches_identity
from lib.nginx_public_name import with_public_name
from lib.remote_utils import install_package, is_package_installed, is_service_active, missing_packages, run
from lib.source_revision import source_revision
from lib.static_publication import GODOT_PROFILE_FILE
from lib.validation import (
    validate_filesystem_path,
    validate_network_ip_or_cidr,
    validate_network_port,
)
from lib.validators import validate_host, validate_username


INSTALLED_SOURCE_ROOT = "/opt/basaltwater"
GODOT_WEB_ROOT = "/srv/basaltwater/web"
LEGACY_GAMES_ROOT = f"{GODOT_WEB_ROOT}/games"
INTERNAL_WEB_SITES_ROOT = f"{GODOT_WEB_ROOT}/sites"
GODOT_WEB_CA_DOWNLOAD = f"{GODOT_WEB_ROOT}/basaltwater-ca.crt"
GODOT_WEB_PKI_DIR = "/var/lib/basaltwater/internal-web-pki"
GODOT_WEB_CA_CERT = f"{GODOT_WEB_PKI_DIR}/ca.crt"
GODOT_WEB_CA_KEY = f"{GODOT_WEB_PKI_DIR}/ca.key"
GODOT_WEB_CERT = f"{GODOT_WEB_PKI_DIR}/server.crt"
GODOT_WEB_KEY = f"{GODOT_WEB_PKI_DIR}/server.key"
GODOT_WEB_TRUST_CERT = (
    "/usr/local/share/ca-certificates/basaltwater-internal-web-ca.crt"
)
GODOT_WEB_NGINX_SITE = "/etc/nginx/sites-available/basaltwater-godot-web"
GODOT_WEB_NGINX_LINK = "/etc/nginx/sites-enabled/basaltwater-godot-web"
GODOT_WEB_URL_FILE = "/etc/basaltwater/internal-web/base-url"
GODOT_WEB_PUBLISHER = "/opt/basaltwater/common/service_tools/godot_web_publish.py"
GODOT_WEB_PUBLISHER_LINK = "/usr/local/bin/godot-web-publish"
GODOT_WEB_UTILITY = "/opt/basaltwater/common/service_tools/basaltwater_web.py"
GODOT_WEB_UTILITY_LINK = "/usr/local/bin/basaltwater-web"
GODOT_WEB_CONTROL = "/opt/basaltwater/common/service_tools/basaltwater_web_control.py"
GODOT_WEB_CONTROL_UNIT = "/etc/systemd/system/basaltwater-web-control.service"
GODOT_WEB_POLICY_FILE = "/etc/basaltwater/internal-web/policy.json"
GODOT_WEB_FORWARD_PORT_MIN = 8444
GODOT_WEB_FORWARD_PORT_MAX = 8999
GODOT_AGENT_SKILLS_ROOT = "/opt/basaltwater/common/agent_skills"
GODOT_AGENT_SKILLS = (
    *BASE_AGENT_SKILL_NAMES,
    "basaltwater-godot-web",
    "basaltwater-web-gateway",
)

_NGINX_MARKER = "# Managed by basaltwater Godot web hosting"
_LEGACY_GAMES_LOCATION = "location /games/ {"
_LOCAL_CA_COMMON_NAME = "basaltwater VM-local Web CA"
_CHROMIUM_CA_NICKNAME = "basaltwater internal web CA"
_CHROMIUM_NSS_DB_RELATIVE = (".local", "share", "pki", "nssdb")
_CHROMIUM_NSS_LEGACY_DB_RELATIVE = (".pki", "nssdb")
_CERTIFICATE_RENEWAL_SECONDS = 30 * 24 * 60 * 60


def _ensure_managed_directory(path: str, mode: int) -> None:
    """Create one managed directory without accepting a symlink target."""

    validate_filesystem_path(path, must_exist=False)
    if os.path.lexists(path):
        if os.path.islink(path) or not os.path.isdir(path):
            raise RuntimeError(f"Refusing unsafe managed web directory: {path}")
    else:
        os.makedirs(path, mode=mode)
    os.chmod(path, mode)


def validate_web_identities(values: list[str]) -> list[str]:
    """Validate and normalize certificate DNS names and IP addresses."""

    identities: list[str] = []
    seen: set[str] = set()
    for value in values:
        normalized = value.strip().rstrip(".")
        if normalized.startswith("[") and normalized.endswith("]"):
            normalized = normalized[1:-1]
        try:
            normalized = str(ipaddress.ip_address(normalized))
        except ValueError:
            normalized = normalized.lower()
            if not validate_host(normalized):
                raise ValueError(f"Invalid internal HTTPS identity: {value}")
        if normalized not in seen:
            seen.add(normalized)
            identities.append(normalized)
    if not identities:
        raise ValueError("At least one internal HTTPS identity is required")
    return identities


def identities_for_config(host: str, system_hostname: str | None = None) -> list[str]:
    """Return stable certificate identities for one configured target."""

    values = [host]
    if system_hostname:
        values.append(system_hostname)
    values.extend(("localhost", "127.0.0.1", "::1"))
    return validate_web_identities(values)


def discover_local_web_identities() -> list[str]:
    """Return active interface addresses and hostnames for HTTPS access."""

    from lib.headscale.client import magic_dns_name

    values: list[str] = []
    result = run("hostname -I", check=False, capture_output=True)
    if result.returncode == 0:
        values.extend((result.stdout or "").split())
    values.extend(
        (socket.getfqdn(), socket.gethostname(), magic_dns_name() or "",
         "localhost", "127.0.0.1", "::1")
    )

    identities: list[str] = []
    for value in values:
        if not value:
            continue
        try:
            normalized = validate_web_identities([value])[0]
        except ValueError:
            continue
        if normalized not in identities:
            identities.append(normalized)
    return identities


def _extract_pem_public_key(text: str) -> str:
    begin = "-----BEGIN PUBLIC KEY-----"
    end = "-----END PUBLIC KEY-----"
    start = text.find(begin)
    finish = text.find(end, start) if start >= 0 else -1
    if start < 0 or finish < 0:
        return ""
    return text[start : finish + len(end)].strip()


def _parse_openssl_san_identities(text: str) -> set[str]:
    identities: set[str] = set()
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if "Subject Alternative Name:" not in line:
            continue
        san_lines = []
        for candidate in lines[index + 1 :]:
            if not candidate.startswith((" ", "\t")):
                break
            san_lines.append(candidate.strip())
        for token in ",".join(san_lines).split(","):
            entry = token.strip()
            if entry.startswith("DNS:"):
                identities.add(entry[4:].strip().rstrip(".").lower())
            elif entry.startswith("IP Address:"):
                raw_ip = entry[11:].strip()
                try:
                    identities.add(str(ipaddress.ip_address(raw_ip)))
                except ValueError:
                    pass
    return identities


def _certificate_is_usable(
    cert_path: str,
    key_path: str,
    identities: list[str],
) -> bool:
    if not os.path.isfile(cert_path) or not os.path.isfile(key_path):
        return False
    cert_info = run(
        [
            "openssl",
            "x509",
            "-noout",
            "-checkend",
            str(_CERTIFICATE_RENEWAL_SECONDS),
            "-pubkey",
            "-ext",
            "subjectAltName",
            "-in",
            cert_path,
        ],
        check=False,
        capture_output=True,
    )
    if cert_info.returncode != 0:
        return False
    stdout = getattr(cert_info, "stdout", None) or ""
    cert_pem = _extract_pem_public_key(stdout)
    key_pubkey = run(
        ["openssl", "pkey", "-in", key_path, "-pubout"],
        check=False,
        capture_output=True,
    )
    key_pem = _extract_pem_public_key(getattr(key_pubkey, "stdout", None) or "")
    if key_pubkey.returncode != 0 or not cert_pem or cert_pem != key_pem:
        return False
    san_identities = _parse_openssl_san_identities(stdout)
    for identity in identities:
        try:
            normalized = str(ipaddress.ip_address(identity))
        except ValueError:
            normalized = identity.strip().rstrip(".").lower()
        if normalized in san_identities:
            continue
        if not certificate_matches_identity(cert_path, identity):
            return False
    return True


def _fsync_and_replace(source: str, destination: str) -> None:
    """Flush a newly generated file to disk before atomically publishing it."""
    with open(source, "rb") as file_obj:
        os.fsync(file_obj.fileno())
    os.replace(source, destination)
    _fsync_directory(os.path.dirname(destination) or ".")


def _managed_pair_is_partial(cert_path: str, key_path: str) -> bool:
    return os.path.exists(cert_path) != os.path.exists(key_path)


def _openssl_extensions(identities: list[str]) -> str:
    alternative_names: list[str] = []
    dns_index = 0
    ip_index = 0
    for identity in identities:
        try:
            ipaddress.ip_address(identity)
        except ValueError:
            dns_index += 1
            alternative_names.append(f"DNS.{dns_index} = {identity}")
        else:
            ip_index += 1
            alternative_names.append(f"IP.{ip_index} = {identity}")
    return "\n".join(
        [
            "[server_cert]",
            "basicConstraints = critical,CA:FALSE",
            "keyUsage = critical,digitalSignature,keyEncipherment",
            "extendedKeyUsage = serverAuth",
            "subjectAltName = @alternative_names",
            "",
            "[alternative_names]",
            *alternative_names,
            "",
        ]
    )


def _ensure_local_ca() -> bool:
    """Create the VM-local CA once and preserve its trust identity."""

    if _managed_pair_is_partial(GODOT_WEB_CA_CERT, GODOT_WEB_CA_KEY):
        raise RuntimeError("The managed internal-web CA is incomplete")
    if os.path.lexists(GODOT_WEB_CA_CERT) or os.path.lexists(GODOT_WEB_CA_KEY):
        _check_local_pki(require_leaf=False)
        if not certificate_key_matches(GODOT_WEB_CA_CERT, GODOT_WEB_CA_KEY):
            raise RuntimeError("The managed internal-web CA key does not match")
        return False

    prior_files = (GODOT_WEB_CERT, GODOT_WEB_KEY, GODOT_WEB_TRUST_CERT, GODOT_WEB_CA_DOWNLOAD)
    if any(os.path.lexists(path) for path in prior_files):
        raise RuntimeError("The existing internal-web CA is missing. Restore its certificate and key before setup.")

    _ensure_managed_directory(GODOT_WEB_PKI_DIR, 0o700)
    parent = os.path.dirname(GODOT_WEB_PKI_DIR)
    with tempfile.TemporaryDirectory(prefix=".web-ca-", dir=parent) as temporary_dir:
        staged = os.path.join(temporary_dir, "pki")
        os.mkdir(staged, 0o700)
        cert_path = os.path.join(staged, "ca.crt")
        key_path = os.path.join(staged, "ca.key")
        run(
            "openssl req -x509 -newkey rsa:3072 -sha256 -nodes -days 3650 "
            f"-subj {shlex.quote('/CN=' + _LOCAL_CA_COMMON_NAME)} "
            "-addext 'basicConstraints=critical,CA:TRUE' "
            "-addext 'keyUsage=critical,keyCertSign,cRLSign' "
            f"-keyout {shlex.quote(key_path)} -out {shlex.quote(cert_path)}",
            check=True,
        )
        os.chmod(key_path, 0o600)
        os.chmod(cert_path, 0o644)
        if not certificate_key_matches(cert_path, key_path):
            raise RuntimeError("The new internal-web CA key does not match")
        fsync_tree(staged)
        # Directory replacement only succeeds if the destination is still empty.
        os.replace(staged, GODOT_WEB_PKI_DIR)
        _fsync_directory(parent)
    return True


def _ensure_local_server_certificate(identities: list[str]) -> bool:
    """Issue or renew a server certificate from the preserved local CA."""

    if _certificate_is_usable(GODOT_WEB_CERT, GODOT_WEB_KEY, identities):
        verified = run(
            "openssl verify -purpose sslserver -no-CApath -no-CAstore "
            f"-CAfile {shlex.quote(GODOT_WEB_CA_CERT)} "
            f"{shlex.quote(GODOT_WEB_CERT)}",
            check=False,
            capture_output=True,
        )
        if verified.returncode == 0:
            return False
    _ensure_managed_directory(GODOT_WEB_PKI_DIR, 0o700)
    _publish_local_server_certificate(identities)
    return True


def _check_local_pki(*, require_leaf: bool) -> None:
    """Setup can rebuild a partial leaf. Scheduled renewal needs its original SANs."""
    directory = Path(GODOT_WEB_PKI_DIR)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise RuntimeError("Unsafe internal web certificate directory")
    required = {"ca.crt", "ca.key"}
    expected = required | {"server.crt", "server.key"}
    if require_leaf:
        required.add("server.crt")
    contents = set(os.listdir(directory))
    if not required <= contents <= expected:
        raise RuntimeError("Incomplete or unexpected internal web certificate files")
    for name in contents:
        info = (directory / name).lstat()
        forbidden = 0o077 if name.endswith(".key") else 0o022
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & forbidden:
            raise RuntimeError(f"Unsafe internal web certificate file {name}")


def _publish_local_server_certificate(
    identities: list[str],
    *,
    activate: Callable[[], None] | None = None,
    restore: Callable[[], None] | None = None,
) -> None:
    """Publish a verified key and leaf together, retaining the CA and rollback pair."""
    _check_local_pki(require_leaf=activate is not None)
    parent = os.path.dirname(GODOT_WEB_PKI_DIR)
    staged = tempfile.mkdtemp(prefix=".web-renewal-", dir=parent)
    keep_backup = False
    try:
        for name in ("ca.key", "ca.crt"):
            os.link(os.path.join(GODOT_WEB_PKI_DIR, name), os.path.join(staged, name))
        _issue_local_server_certificate(identities, staged)
        cert, key = os.path.join(staged, "server.crt"), os.path.join(staged, "server.key")
        run(["openssl", "verify", "-purpose", "sslserver", "-no-CApath", "-no-CAstore",
             "-CAfile", GODOT_WEB_CA_CERT, cert], capture_output=True)
        if not _certificate_is_usable(cert, key, identities):
            raise RuntimeError("The staged internal HTTPS certificate failed validation")
        if not exchange_paths(staged, GODOT_WEB_PKI_DIR):
            raise RuntimeError("The filesystem cannot atomically exchange certificate directories")
        keep_backup = True
        try:
            _fsync_directory(parent)
            if activate is not None:
                activate()
        except BaseException:
            if not exchange_paths(staged, GODOT_WEB_PKI_DIR):
                raise RuntimeError(f"Could not restore the previous certificate pair from {staged}")
            keep_backup = False
            _fsync_directory(parent)
            if restore is not None:
                restore()
            raise
        keep_backup = False
    finally:
        if not keep_backup:
            # Never recursively delete unexpected files added during issuance.
            for name in ("server.key", "server.crt", "ca.key", "ca.crt"):
                (Path(staged) / name).unlink(missing_ok=True)
            os.rmdir(staged)


def _issue_local_server_certificate(identities: list[str], directory: str) -> None:
    """Issue a fresh key and leaf under the existing VM CA in a private directory."""
    with tempfile.TemporaryDirectory(
        prefix=".server-", dir=directory
    ) as temporary_dir:
        key_path = os.path.join(temporary_dir, "server.key")
        request_path = os.path.join(temporary_dir, "server.csr")
        cert_path = os.path.join(temporary_dir, "server.crt")
        extension_path = os.path.join(temporary_dir, "extensions.cnf")
        write_text_atomic(
            extension_path,
            _openssl_extensions(identities),
            mode=0o600,
        )
        run(
            "openssl req -new -newkey rsa:3072 -sha256 -nodes "
            "-subj '/CN=basaltwater internal web' "
            f"-keyout {shlex.quote(key_path)} -out {shlex.quote(request_path)}",
            check=True,
            capture_output=True,
        )
        serial = secrets.token_hex(16)
        run(
            "openssl x509 -req -sha256 -days 397 "
            f"-in {shlex.quote(request_path)} "
            f"-CA {shlex.quote(GODOT_WEB_CA_CERT)} "
            f"-CAkey {shlex.quote(GODOT_WEB_CA_KEY)} "
            f"-set_serial 0x{serial} "
            f"-extfile {shlex.quote(extension_path)} -extensions server_cert "
            f"-out {shlex.quote(cert_path)}",
            check=True,
            capture_output=True,
        )
        os.chmod(key_path, 0o600)
        os.chmod(cert_path, 0o644)
        _fsync_and_replace(key_path, os.path.join(directory, "server.key"))
        _fsync_and_replace(cert_path, os.path.join(directory, "server.crt"))


def _install_local_ca_trust() -> bool:
    with open(GODOT_WEB_CA_CERT, encoding="utf-8") as cert_file:
        content = cert_file.read()
    previous = None
    try:
        with open(GODOT_WEB_TRUST_CERT, encoding="utf-8") as cert_file:
            previous = cert_file.read()
    except OSError:
        pass
    if previous == content:
        return False
    write_text_atomic(GODOT_WEB_TRUST_CERT, content, mode=0o644)
    run("update-ca-certificates", check=True)
    return True


def _pem_payload(content: str) -> str:
    """Return normalized base64 content from one PEM certificate."""

    return "".join(
        line.strip()
        for line in content.splitlines()
        if line.strip() and not line.startswith("-----")
    )


def _install_chromium_ca_trust(users: list[str]) -> bool:
    """Trust the VM-local CA in each managed user's Chromium NSS database."""

    if not is_package_installed("libnss3-tools") and not install_package(
        "NSS certificate tools",
        "libnss3-tools",
        "apt-get -o DPkg::Lock::Timeout=60 install -y -qq libnss3-tools",
    ):
        raise RuntimeError("Failed to install Chromium certificate trust tools")

    with open(GODOT_WEB_TRUST_CERT, encoding="utf-8") as cert_file:
        expected_payload = _pem_payload(cert_file.read())
    changed = False
    for username in users:
        if not validate_username(username):
            raise ValueError(f"Invalid Chromium trust username: {username}")
        account = pwd.getpwnam(username)
        home = account.pw_dir
        validate_filesystem_path(home, must_exist=True)
        legacy_database = os.path.join(home, *_CHROMIUM_NSS_LEGACY_DB_RELATIVE)
        database_dir = (
            legacy_database
            if os.path.isdir(legacy_database)
            else os.path.join(home, *_CHROMIUM_NSS_DB_RELATIVE)
        )
        validate_filesystem_path(database_dir, must_exist=False)
        if os.path.lexists(database_dir) and (
            os.path.islink(database_dir) or not os.path.isdir(database_dir)
        ):
            raise RuntimeError(
                f"Refusing unsafe Chromium certificate database: {database_dir}"
            )

        safe_username = shlex.quote(username)
        safe_home = shlex.quote(home)
        safe_database_dir = shlex.quote(database_dir)
        database = shlex.quote(f"sql:{database_dir}")
        user_command = f"runuser -u {safe_username} -- env HOME={safe_home}"
        database_dir_ready = False
        try:
            dir_stat = os.lstat(database_dir)
            expected_uid = getattr(account, "pw_uid", None)
            database_dir_ready = (
                stat.S_ISDIR(dir_stat.st_mode)
                and stat.S_IMODE(dir_stat.st_mode) == 0o700
                and expected_uid is not None
                and dir_stat.st_uid == expected_uid
            )
        except OSError:
            pass
        if not database_dir_ready:
            run(
                f"{user_command} mkdir -p -- {safe_database_dir}",
                check=True,
            )
            run(
                f"{user_command} chmod 700 -- {safe_database_dir}",
                check=True,
            )
        database_created = not os.path.isfile(os.path.join(database_dir, "cert9.db"))
        if database_created:
            run(
                f"{user_command} certutil -N --empty-password -d {database}",
                check=True,
            )

        safe_nickname = shlex.quote(_CHROMIUM_CA_NICKNAME)
        existing = run(
            f"{user_command} certutil -L -d {database} -n {safe_nickname} "
            "-a -f /dev/null",
            check=False,
            capture_output=True,
        )
        same_certificate = (
            existing.returncode == 0
            and _pem_payload(existing.stdout or "") == expected_payload
        )
        if same_certificate:
            run(
                f"{user_command} certutil -M -d {database} -n {safe_nickname} "
                "-t 'C,,' -f /dev/null",
                check=True,
            )
            changed = database_created or changed
            continue
        if existing.returncode == 0:
            run(
                f"{user_command} certutil -D -d {database} -n {safe_nickname} "
                "-f /dev/null",
                check=True,
            )
        run(
            f"{user_command} certutil -A -d {database} -n {safe_nickname} "
            f"-t 'C,,' -i {shlex.quote(GODOT_WEB_TRUST_CERT)} -f /dev/null",
            check=True,
        )
        changed = True
    return changed


def _letsencrypt_certificate(identities: list[str]) -> tuple[str, str] | None:
    """Reuse an already enrolled public certificate when it covers all names."""

    try:
        ipaddress.ip_address(identities[0])
    except ValueError:
        pass
    else:
        return None
    if identities[0] == "localhost":
        return None
    dns_identities: list[str] = []
    for identity in identities:
        try:
            ipaddress.ip_address(identity)
        except ValueError:
            if identity != "localhost":
                dns_identities.append(identity)
    for identity in dns_identities:
        cert_path = f"/etc/letsencrypt/live/{identity}/fullchain.pem"
        key_path = f"/etc/letsencrypt/live/{identity}/privkey.pem"
        if _certificate_is_usable(cert_path, key_path, dns_identities):
            return cert_path, key_path
    return None


def _certificate_for_identities(
    identities: list[str],
) -> tuple[str, str, bool, bool]:
    public_pair = _letsencrypt_certificate(identities)
    if public_pair:
        return public_pair[0], public_pair[1], False, False
    ca_changed = _ensure_local_ca()
    cert_changed = _ensure_local_server_certificate(identities)
    trust_changed = _install_local_ca_trust()
    return GODOT_WEB_CERT, GODOT_WEB_KEY, True, ca_changed or cert_changed or trust_changed


def _url_host(identity: str) -> str:
    return f"[{identity}]" if ":" in identity else identity


def _base_url(identities: list[str]) -> str:
    preferred = next(
        (identity for identity in identities if identity not in {"localhost", "127.0.0.1", "::1"}),
        identities[0],
    )
    return f"https://{_url_host(preferred)}:{GODOT_WEB_HTTPS_PORT}"


def render_nginx_config(
    cert_path: str, key_path: str, *, migrating_games: bool = False,
    public_name: Mapping[str, str] | None = None,
) -> str:
    """Render the isolated HTTPS static host for web games and tools."""
    legacy_route = '''    location /games/ {
        autoindex on;
        try_files $uri $uri/ =404;
        add_header Cross-Origin-Opener-Policy "same-origin" always;
        add_header Cross-Origin-Embedder-Policy "require-corp" always;
        add_header X-Content-Type-Options "nosniff" always;
        add_header Cache-Control "no-cache" always;
    }''' if migrating_games else '''    location ~ "^/games(?:/|$)" {
        return 404;
    }'''

    site_headers = """        add_header Cross-Origin-Opener-Policy $site_coop always;
        add_header Cross-Origin-Embedder-Policy $site_coep always;
        add_header X-Content-Type-Options "nosniff" always;
        add_header Cache-Control "no-cache" always;"""

    return f"{_NGINX_MARKER}\n" + with_public_name(f"""server {{
    listen {GODOT_WEB_HTTPS_PORT} ssl;
    listen [::]:{GODOT_WEB_HTTPS_PORT} ssl;
    http2 on;
    server_name _;

    ssl_certificate {cert_path};
    ssl_certificate_key {key_path};
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_session_cache shared:basaltwater_internal_web:10m;
    ssl_session_timeout 1d;

    root {GODOT_WEB_ROOT};
    index index.html;
    charset utf-8;
    autoindex off;
    gzip on;
    gzip_static on;
    gzip_vary on;
    gzip_types application/wasm application/octet-stream;

    # Keep these outside the location: a matching "if" there disables try_files.
    set $site_coop "";
    set $site_coep "";
    set $site_path "";
    if ($uri ~ "^(/sites/[a-z_][a-z0-9_-]*/[a-z0-9][a-z0-9_-]*)(?:/|$)") {{
        set $site_path $1;
    }}
    if (-f "{GODOT_WEB_ROOT}$site_path/{GODOT_PROFILE_FILE}") {{
        set $site_coop "same-origin";
        set $site_coep "require-corp";
    }}

    location = / {{
        try_files /index.html =404;
    }}

{legacy_route}

    location /sites/ {{
        autoindex on;
        try_files $uri $uri.html $uri.htm $uri/ =404;
        error_page 404 @site_not_found;
{site_headers}
    }}

    # Match deployed static sites, which can supply their own 404 page.
    location @site_not_found {{
        internal;
        try_files $site_path/404.html $site_path/404.htm =404;
{site_headers}
    }}

    location = /basaltwater-ca.crt {{
        default_type application/x-x509-ca-cert;
        try_files /basaltwater-ca.crt =404;
    }}

    location ~ /\\. {{
        deny all;
        access_log off;
        log_not_found off;
    }}
}}
""", public_name)


def _landing_page(base_url: str, local_ca: bool, users: Sequence[str]) -> str:
    trust_note = (
        '<p>This VM uses its own certificate authority. It is already trusted by '
        'software on the VM. For another computer, install '
        '<a href="/basaltwater-ca.crt">the VM CA certificate</a> once.</p>'
        if local_ca
        else "<p>This endpoint is using an existing publicly trusted certificate.</p>"
    )
    user_items = "".join(
        f'<li><a href="/sites/{html.escape(username)}/">'
        f"{html.escape(username)} sites</a></li>"
        for username in users
    )
    catalogs = f"<ul>{user_items}</ul>" if user_items else ""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>basaltwater internal web host</title>
<style>body{{font:16px system-ui,sans-serif;max-width:48rem;margin:3rem auto;padding:0 1rem;line-height:1.5}}code{{background:#eef1f4;padding:.15rem .3rem;border-radius:.2rem}}</style>
</head><body><main><h1>Internal web host</h1>
<p>Static sites and Godot exports are available under <a href="/sites/">/sites/</a>.</p>
{catalogs}
<p>Publish a static project with <code>basaltwater-web publish site</code>.</p>
<p>Publish a Godot project with <code>basaltwater-web publish site --profile godot</code>.</p>
{trust_note}
<p>Base URL: <code>{html.escape(base_url)}</code></p>
</main></body></html>
"""


def _write_if_changed(path: str, content: str, mode: int) -> bool:
    if os.path.islink(path):
        raise RuntimeError(f"Refusing symlinked managed web file: {path}")
    previous = None
    try:
        with open(path, encoding="utf-8") as file_obj:
            previous = file_obj.read()
    except OSError:
        pass
    if previous == content:
        os.chmod(path, mode)
        return False
    write_text_atomic(path, content, mode=mode)
    return True


def _ensure_nginx() -> None:
    missing = missing_packages(("nginx", "openssl"))
    if missing:
        os.environ["DEBIAN_FRONTEND"] = "noninteractive"
        result = run(
            ["apt-get", "-o", "DPkg::Lock::Timeout=60", "install", "-y", "-qq", *missing],
            check=False,
        )
        remaining = missing_packages(missing)
        if result.returncode != 0 or remaining:
            failed = remaining[0] if remaining else missing[0]
            label = "OpenSSL" if failed == "openssl" else failed
            raise RuntimeError(f"Failed to install {label} for internal HTTPS hosting")
    if not is_service_active("nginx"):
        run("systemctl enable --now nginx", check=True)


def _configure_ca_download(local_ca: bool) -> bool:
    """Publish the existing public CA for every shared gateway consumer."""

    validate_filesystem_path(GODOT_WEB_CA_DOWNLOAD, must_exist=False)
    if local_ca:
        with open(GODOT_WEB_CA_CERT, encoding="utf-8") as cert_file:
            return _write_if_changed(GODOT_WEB_CA_DOWNLOAD, cert_file.read(), 0o644)
    if os.path.lexists(GODOT_WEB_CA_DOWNLOAD):
        os.unlink(GODOT_WEB_CA_DOWNLOAD)
        return True
    return False


def _configure_user_roots(users: list[str]) -> bool:
    changed = False
    _ensure_managed_directory(INTERNAL_WEB_SITES_ROOT, 0o755)
    for username in users:
        if not validate_username(username):
            raise ValueError(f"Invalid internal web-host username: {username}")
        account = pwd.getpwnam(username)
        user_root = os.path.join(INTERNAL_WEB_SITES_ROOT, username)
        validate_filesystem_path(user_root, must_exist=False)
        if os.path.lexists(user_root) and (
            os.path.islink(user_root) or not os.path.isdir(user_root)
        ):
            raise RuntimeError(f"Refusing unsafe internal web root: {user_root}")
        if not os.path.isdir(user_root):
            os.mkdir(user_root, mode=0o755)
            changed = True
        os.chown(user_root, account.pw_uid, account.pw_gid)
        os.chmod(user_root, 0o755)
    return changed


def _migrate_legacy_sites(users: list[str]) -> bool:
    if not os.path.lexists(LEGACY_GAMES_ROOT):
        return False
    if os.path.islink(LEGACY_GAMES_ROOT) or not os.path.isdir(LEGACY_GAMES_ROOT):
        raise RuntimeError(f"Refusing unsafe legacy game root: {LEGACY_GAMES_ROOT}")
    changed = False
    for username in users:
        if (not os.path.lexists(os.path.join(LEGACY_GAMES_ROOT, username))
                or pwd.getpwnam(username).pw_uid == 0):
            continue
        # The legacy snapshots and destination are user-owned. Keep all
        # inspection, locking, and file writes inside that user's authority.
        result = run(
            ["runuser", "-u", username, "--", "/usr/bin/python3", "-I",
             GODOT_WEB_UTILITY, "site", "migrate-legacy"],
            cwd="/", check=True, capture_output=True, timeout=3600,
        )
        if result.stdout.strip():
            print(result.stdout.rstrip())
            changed = True
        if result.stderr:
            print(result.stderr.rstrip(), file=sys.stderr)
    return changed


def _configure_landing_page(base_url: str, local_ca: bool, users: list[str]) -> bool:
    path = os.path.join(GODOT_WEB_ROOT, "index.html")
    if os.path.lexists(path):
        if os.path.islink(path) or not os.path.isfile(path):
            raise RuntimeError(f"Refusing unsafe internal web landing page: {path}")
        with open(path, encoding="utf-8") as file_obj:
            if "<title>basaltwater internal web host</title>" not in file_obj.read():
                return False
    return _write_if_changed(path, _landing_page(base_url, local_ca, users), 0o644)


def _configure_site_host(
    base_url: str, local_ca: bool, users: list[str],
    cert_path: str, key_path: str, *, reload_required: bool,
) -> bool:
    public_name = machine_certificate.installed()
    changed = _configure_user_roots(users)
    changed = _configure_landing_page(base_url, local_ca, users) or changed
    if _LEGACY_GAMES_LOCATION in (_read_nginx_site() or ""):
        # Enable Godot isolation at the destination before moving any files.
        # Unmoved games remain reachable if a rolling upgrade is interrupted.
        changed = _configure_nginx_site(
            render_nginx_config(cert_path, key_path, migrating_games=True, public_name=public_name),
            reload_required=True,
        ) or changed
        reload_required = False
    changed = _migrate_legacy_sites(users) or changed
    changed = _configure_nginx_site(
        render_nginx_config(cert_path, key_path, public_name=public_name), reload_required=reload_required,
    ) or changed
    return changed


def _install_managed_link(source: str, destination: str, label: str) -> bool:
    if not os.path.isfile(source):
        raise RuntimeError(f"{label} is missing: {source}")
    os.chmod(source, 0o755)
    if os.path.lexists(destination):
        if (
            os.path.islink(destination)
            and os.path.realpath(destination) == source
        ):
            return False
        raise RuntimeError(f"Refusing to replace unmanaged {label}: {destination}")
    os.symlink(source, destination)
    return True


def _install_publisher_links() -> bool:
    changed = _install_managed_link(
        GODOT_WEB_PUBLISHER,
        GODOT_WEB_PUBLISHER_LINK,
        "Godot web publisher",
    )
    return _install_managed_link(
        GODOT_WEB_UTILITY,
        GODOT_WEB_UTILITY_LINK,
        "basaltwater-web utility",
    ) or changed


def _install_basaltwater_web_link() -> bool:
    return _install_managed_link(
        GODOT_WEB_UTILITY,
        GODOT_WEB_UTILITY_LINK,
        "basaltwater-web utility",
    )


def _configure_web_control_service() -> bool:
    """Run a local root helper for policy-checked, owner-scoped mutations."""

    # The daemon uses the utility's policy loader in-process for each request.
    sources = (GODOT_WEB_CONTROL, GODOT_WEB_UTILITY)
    for path in sources:
        if not os.path.isfile(path):
            raise RuntimeError(f"HTTPS gateway control source is missing: {path}")
    revision = source_revision(Path(INSTALLED_SOURCE_ROOT), map(Path, sources))
    content = f"""# Gateway control revision {revision}
[Unit]
Description=Basaltwater local HTTPS gateway control
After=network.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 {GODOT_WEB_CONTROL} serve
RuntimeDirectory=basaltwater-web
RuntimeDirectoryMode=0755
Restart=on-failure
RestartSec=2
NoNewPrivileges=true
ProtectControlGroups=true
ProtectKernelModules=true
ProtectKernelTunables=true
LockPersonality=true
RestrictSUIDSGID=true

[Install]
WantedBy=multi-user.target
"""
    changed = _write_if_changed(GODOT_WEB_CONTROL_UNIT, content, 0o644)
    if changed:
        run("systemctl daemon-reload", check=True)
    enabled = run(
        "systemctl is-enabled basaltwater-web-control.service",
        check=False,
        capture_output=True,
    )
    if enabled.returncode != 0 or (getattr(enabled, "stdout", None) or "").strip() != "enabled":
        run("systemctl enable basaltwater-web-control.service", check=True)
    if changed:
        run("systemctl restart basaltwater-web-control.service", check=True)
    elif not is_service_active("basaltwater-web-control.service"):
        run("systemctl start basaltwater-web-control.service", check=True)
    if not is_service_active("basaltwater-web-control.service"):
        raise RuntimeError("HTTPS gateway control service did not start")
    return changed


def _configure_web_policy(
    base_url: str,
    cert_path: str,
    key_path: str,
    local_ca: bool,
    users: list[str],
    access_sources: Sequence[str],
    *,
    route_access_sources: Mapping[str, Sequence[str]] | None = None,
    upstream_access_sources: Mapping[int, Sequence[str]] | None = None,
    maintenance: bool = False,
) -> bool:
    from common.godot_steps import _validated_registered_bundles

    # Registration may preserve an existing publisher, never add a new one.
    bundles, registered, _ = _validated_registered_bundles()
    sources = [
        validate_network_ip_or_cidr(source, "internal HTTPS access source")
        for source in access_sources
    ]
    upstream_sources = {
        str(validate_network_port(port, "Protected upstream port", minimum=1024)): [
            validate_network_ip_or_cidr(source, "HTTPS upstream access source")
            for source in allowed
        ]
        for port, allowed in (upstream_access_sources or {}).items()
    }
    public_name = machine_certificate.installed()
    content = json.dumps(
        {
            "access_sources": list(dict.fromkeys(sources)),
            **({"public_name": public_name} if public_name else {}),
            **({"route_access_sources": {
                name: [validate_network_ip_or_cidr(source, "HTTPS route access source") for source in allowed]
                for name, allowed in route_access_sources.items()
            }} if route_access_sources is not None else {}),
            **({"upstream_access_sources": upstream_sources} if upstream_sources else {}),
            "base_url": base_url,
            "ca_certificate": GODOT_WEB_CA_DOWNLOAD if local_ca else None,
            "certificate": cert_path,
            "certificate_key": key_path,
            "forward_port_max": GODOT_WEB_FORWARD_PORT_MAX,
            "forward_port_min": GODOT_WEB_FORWARD_PORT_MIN,
            "users": list(dict.fromkeys(users)),
            "registered_publishers": registered if "web" in bundles else [],
            "maintenance": maintenance,
            "version": 1,
        },
        indent=2,
        sort_keys=True,
    ) + "\n"
    _ensure_managed_directory(os.path.dirname(GODOT_WEB_POLICY_FILE), 0o755)
    # Stage privately; the utility acquires the lock before replacing live policy.
    with tempfile.TemporaryDirectory(prefix="basaltwater-web-policy-") as directory:
        staged_policy = os.path.join(directory, "policy.json")
        write_text_atomic(staged_policy, content, mode=0o600)
        result = run(
            f"{shlex.quote(GODOT_WEB_UTILITY_LINK)} forward reconcile "
            f"--policy {shlex.quote(staged_policy)} --lock-timeout 300 --json",
            check=False,
            capture_output=True,
        )
    if result.returncode != 0:
        detail = command_error(result, "forward reconciliation failed")
        raise RuntimeError(f"Could not reconcile HTTPS forwards: {detail}")
    try:
        payload = json.loads(result.stdout)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("HTTPS gateway returned an invalid policy result") from exc
    if (
        not isinstance(payload, dict)
        or payload.get("reconciled") is not True
        or not isinstance(payload.get("policy_changed"), bool)
    ):
        raise RuntimeError("HTTPS gateway returned an invalid policy result")
    return payload["policy_changed"]


def configure_godot_agent_skills(username: str, agent_tools: Sequence[str]) -> bool:
    """Install shared Godot workflow skills for selected coding-agent users."""

    return install_managed_agent_skills(
        username,
        list(agent_tools),
        GODOT_AGENT_SKILLS,
        source_root=GODOT_AGENT_SKILLS_ROOT,
    )


def _read_nginx_site() -> str | None:
    if os.path.islink(GODOT_WEB_NGINX_SITE):
        raise RuntimeError(f"Refusing symlinked Nginx site: {GODOT_WEB_NGINX_SITE}")
    if not os.path.exists(GODOT_WEB_NGINX_SITE):
        return None
    if not os.path.isfile(GODOT_WEB_NGINX_SITE):
        raise RuntimeError(f"Refusing unmanaged Nginx site: {GODOT_WEB_NGINX_SITE}")
    with open(GODOT_WEB_NGINX_SITE, encoding="utf-8") as site_file:
        content = site_file.read()
    if _NGINX_MARKER not in content:
        raise RuntimeError(f"Refusing unmanaged Nginx site: {GODOT_WEB_NGINX_SITE}")
    return content


def _configure_nginx_site(content: str, *, reload_required: bool = False) -> bool:
    previous_content = _read_nginx_site()
    config_changed = previous_content != content
    link_exists = os.path.lexists(GODOT_WEB_NGINX_LINK)
    if link_exists and (
        not os.path.islink(GODOT_WEB_NGINX_LINK)
        or os.path.realpath(GODOT_WEB_NGINX_LINK) != GODOT_WEB_NGINX_SITE
    ):
        raise RuntimeError(f"Refusing unmanaged Nginx link: {GODOT_WEB_NGINX_LINK}")
    link_created = False
    try:
        if config_changed:
            write_text_atomic(GODOT_WEB_NGINX_SITE, content, mode=0o644)
        if not link_exists:
            os.symlink(GODOT_WEB_NGINX_SITE, GODOT_WEB_NGINX_LINK)
            link_created = True
        changed = config_changed or link_created
        validation = run("nginx -t", check=False, capture_output=True)
        if validation.returncode != 0:
            raise RuntimeError("Nginx rejected the internal HTTPS site configuration")
        if changed or reload_required:
            if run("systemctl reload nginx", check=False).returncode != 0:
                raise RuntimeError("Nginx could not reload the internal HTTPS site configuration")
    except (OSError, RuntimeError):
        if link_created:
            os.unlink(GODOT_WEB_NGINX_LINK)
        if config_changed:
            if previous_content is not None:
                write_text_atomic(GODOT_WEB_NGINX_SITE, previous_content, mode=0o644)
            elif os.path.exists(GODOT_WEB_NGINX_SITE):
                os.unlink(GODOT_WEB_NGINX_SITE)
        raise
    return changed


def configure_godot_web_host(
    identities: list[str],
    users: list[str],
    access_sources: Sequence[str] = (),
    *,
    maintenance: bool = False,
) -> bool:
    """Reconcile a ready-to-publish HTTPS origin for registered Godot users."""

    normalized_identities = validate_web_identities(
        [*identities, *discover_local_web_identities()]
    )
    normalized_users = list(dict.fromkeys(users))
    # The policy reconciliation below invokes basaltwater-web, so install its
    # managed launcher before reconciling the first policy on a fresh host.
    changed = _install_publisher_links()
    base_url, local_ca, cert_path, key_path, certificate_changed = configure_internal_web_host(
        normalized_identities,
        normalized_users,
        access_sources,
        _discover_local=False,
        maintenance=maintenance,
    )
    changed = certificate_changed or changed
    changed = _configure_site_host(
        base_url, local_ca, normalized_users, cert_path, key_path,
        reload_required=certificate_changed or not local_ca,
    ) or changed
    changed = _configure_web_control_service() or changed
    fingerprint = hashlib.sha256()
    if local_ca:
        with open(GODOT_WEB_CA_CERT, "rb") as cert_file:
            fingerprint.update(cert_file.read())
    print(f"  ✓ Internal sites and Godot web exports: {base_url}/sites/")
    if local_ca:
        print(
            "  ✓ VM-local CA installed on the VM; remote clients can enroll "
            f"{base_url}/basaltwater-ca.crt (SHA-256 {fingerprint.hexdigest()})"
        )
    return changed


def configure_internal_certificate(identities: list[str]) -> tuple[str, str, bool, bool]:
    """Issue or reuse a certificate without installing a web server or gateway."""
    normalized = validate_web_identities(identities)
    if not is_package_installed("openssl") and not install_package(
        "OpenSSL", "openssl", "apt-get -o DPkg::Lock::Timeout=60 install -y -qq openssl",
    ):
        raise RuntimeError("Failed to install OpenSSL for internal HTTPS")
    return _certificate_for_identities(normalized)


def configure_internal_web_tls(identities: list[str]) -> tuple[str, str, bool, bool]:
    """Prepare a certificate and public CA download without publishing sites.

    Host panels on hypervisors need TLS without the shared static-site host,
    Chromium trust setup, forwarding policy, or privileged web-control helper.
    """

    normalized = validate_web_identities(identities)
    _ensure_nginx()
    _ensure_managed_directory(GODOT_WEB_ROOT, 0o755)
    cert_path, key_path, local_ca, changed = _certificate_for_identities(normalized)
    changed = _configure_ca_download(local_ca) or changed
    return cert_path, key_path, local_ca, changed


def configure_internal_web_host(
    identities: list[str],
    users: list[str],
    access_sources: Sequence[str] = (),
    *,
    configure_static_site: bool = False,
    install_utility: bool = False,
    route_access_sources: Mapping[str, Sequence[str]] | None = None,
    upstream_access_sources: Mapping[int, Sequence[str]] | None = None,
    _discover_local: bool = True,
    maintenance: bool = False,
) -> tuple[str, bool, str, str, bool]:
    """Ensure the shared internal HTTPS origin and forwarding policy exist."""

    local_identities = discover_local_web_identities() if _discover_local else []
    normalized_identities = validate_web_identities(
        [*identities, *local_identities]
    )
    normalized_users = list(dict.fromkeys(users))
    _ensure_nginx()
    _ensure_managed_directory(GODOT_WEB_ROOT, 0o755)
    cert_path, key_path, local_ca, certificate_changed = _certificate_for_identities(
        normalized_identities
    )
    certificate_changed = _configure_ca_download(local_ca) or certificate_changed
    if local_ca:
        _install_chromium_ca_trust(normalized_users)
    base_url = _base_url(normalized_identities)
    _write_if_changed(GODOT_WEB_URL_FILE, base_url + "\n", 0o644)
    if install_utility:
        _install_basaltwater_web_link()
    if configure_static_site:
        _configure_site_host(
            base_url, local_ca, normalized_users, cert_path, key_path,
            reload_required=certificate_changed or not local_ca,
        )
    _configure_web_policy(
        base_url,
        cert_path,
        key_path,
        local_ca,
        normalized_users,
        access_sources,
        maintenance=maintenance,
        route_access_sources=route_access_sources,
        upstream_access_sources=upstream_access_sources,
    )
    if install_utility:
        _configure_web_control_service()
    return base_url, local_ca, cert_path, key_path, certificate_changed


__all__ = [
    "GODOT_WEB_CA_DOWNLOAD",
    "INTERNAL_WEB_SITES_ROOT",
    "configure_godot_agent_skills",
    "configure_internal_web_host",
    "configure_internal_certificate",
    "configure_internal_web_tls",
    "configure_godot_web_host",
    "discover_local_web_identities",
    "identities_for_config",
    "render_nginx_config",
    "validate_web_identities",
]
