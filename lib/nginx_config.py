"""Nginx configuration generator for deployed applications."""

from __future__ import annotations

import base64
from collections.abc import Callable
import hashlib
import ipaddress
import os
import re
from pathlib import Path
import select
import shlex
import shutil
import stat
import tempfile
import time
from typing import NamedTuple, Optional, Sequence

from lib.types import Deployments, StrList, PathPair
from lib.atomic_io import fsync_tree, remove_file_durable, write_bytes_atomic, write_json_atomic
from lib.operation_state import OperationStateStore
from lib.remote_utils import is_dry_run, run
from lib.validation import validate_filesystem_path
from lib.validators import validate_host


SSL_PROTOCOLS = "TLSv1.2 TLSv1.3"
SSL_CIPHERS = "ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-GCM-SHA256:ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384"
NGINX_SITES_AVAILABLE_DIR = "/etc/nginx/sites-available"
NGINX_SITES_ENABLED_DIR = "/etc/nginx/sites-enabled"
PRESERVED_SITE_PREFIXES = ("antistatic_", "gogs_", "webhook_")
GENERATED_CONFIG_MARKER = "# Managed by basaltwater deployment nginx generator"
_HSTS = "max-age=63072000; includeSubDomains"
_IMMUTABLE = "public, max-age=31536000, immutable"
# Debian's list omits both. Browsers refuse module scripts without a JavaScript type.
_MIME_TYPES = """    include /etc/nginx/mime.types;
    types {
        application/javascript mjs;
        application/manifest+json webmanifest;
    }"""


class NginxPauseRecoveryRequired(RuntimeError):
    """Keep maintenance routes in place until release recovery is confirmed."""


def _nginx_workers() -> tuple[int, dict[int, bytes]]:
    """Observe live Debian nginx worker processes under its systemd master."""
    result = run(["systemctl", "show", "nginx.service", "-p", "MainPID", "--value"],
                 capture_output=True, timeout=5)
    master = int(result.stdout.strip())
    if master <= 1:
        raise RuntimeError("Cannot identify the Nginx master process")
    # Read the service's process list, including workers already draining from
    # an earlier reload. /proc/<pid>/task/<pid>/children can omit a sibling
    # while another child is exiting.
    processes = {int(pid) for pid in Path("/sys/fs/cgroup/system.slice/nginx.service/cgroup.procs").read_text().split()}
    if master not in processes:
        raise RuntimeError("Nginx master is outside its managed service cgroup")
    workers = {}
    for pid in processes:
        try:
            with Path(f"/proc/{pid}/cmdline").open("rb") as command:
                title = command.read(256).partition(b"\0")[0].strip()
        except FileNotFoundError:
            continue
        if title.startswith(b"nginx: worker process"):
            workers[pid] = title
    return master, workers


def _reload_for_maintenance() -> None:
    """Require a new worker generation and drain the old one before replacement."""
    master, workers = _nginx_workers()
    if not workers:
        raise RuntimeError("Cannot verify existing Nginx workers before maintenance")
    descriptors = []
    try:
        pending = select.poll()
        for pid in workers:
            try:
                descriptor = os.pidfd_open(pid)
            except ProcessLookupError:
                continue
            descriptors.append(descriptor)
            pending.register(descriptor, select.POLLIN)
        if not descriptors:
            raise RuntimeError("Nginx workers changed before maintenance could begin")
        remaining = set(descriptors)
        run("systemctl reload nginx", timeout=15)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            for descriptor, _events in pending.poll(100):
                pending.unregister(descriptor)
                remaining.remove(descriptor)
            current_master, current_workers = _nginx_workers()
            if current_master != master:
                raise RuntimeError("Nginx master changed during maintenance reload")
            if (current_workers and not workers.keys() & current_workers.keys()
                    and all(title == b"nginx: worker process" for title in current_workers.values())
                    and not remaining):
                return
        raise RuntimeError("Nginx workers did not drain before maintenance; release was left active")
    finally:
        for descriptor in descriptors:
            os.close(descriptor)


def _config_name_for_domain(domain: Optional[str], site_owner: str = "deployment") -> str:
    return ("webhook_" if site_owner == "webhook" else "") + (domain.replace('.', '_') if domain else 'default')


def _remove_path(path: str) -> None:
    remove_file_durable(path)


def _read_config_file(path: str) -> tuple[bytes, int, int, int]:
    validate_filesystem_path(path)
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"Unsafe Nginx configuration file: {path}")
        content = handle.read(1024 * 1024 + 1)
        if len(content) > 1024 * 1024:
            raise ValueError(f"Nginx configuration file exceeds 1 MiB: {path}")
    return content, stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid


def _is_basaltwater_deployment_site(path: str) -> bool:
    read_path = os.path.realpath(path) if os.path.islink(path) else path
    if os.path.isdir(read_path):
        return False
    try:
        content = _read_config_file(read_path)[0].decode("utf-8")
    except (OSError, UnicodeError):
        return False

    if GENERATED_CONFIG_MARKER in content:
        return True

    # Legacy generated deployment configs predate the explicit marker. Keep the
    # heuristic narrow so unrelated nginx sites are not swept up.
    return all(token in content for token in (
        "map $uri $assets_expires_",
        "map $uri $assets_cc_",
        "location /.well-known/acme-challenge/",
        "add_header Strict-Transport-Security",
    ))


def _assert_managed_config_names(current_config_names: set[str], site_owner: str = "deployment") -> None:
    """Refuse to replace a same-named Nginx site not owned by basaltwater."""
    for directory in (NGINX_SITES_AVAILABLE_DIR, NGINX_SITES_ENABLED_DIR):
        for name in current_config_names:
            if site_owner == "deployment" and name.startswith(PRESERVED_SITE_PREFIXES):
                raise ValueError("Deployment name conflicts with a service-owned Nginx site")
            path = os.path.join(directory, name)
            if os.path.lexists(path) and not _is_basaltwater_deployment_site(path):
                raise RuntimeError(
                    f"Refusing to replace unmanaged Nginx configuration: {path}"
                )


def _reconcile_deployment_sites(
    current_config_names: set[str],
    managed_config_names: Optional[set[str]] = None,
) -> None:
    """Remove stale app deployment nginx sites before writing current ones.

    App deployments own unprefixed ``sites-available``/``sites-enabled`` names
    such as ``example_com`` and ``default``. Prefix-owned service configs (Gogs,
    antistatic) are managed by their own setup steps and must be left alone.
    """
    for directory in (NGINX_SITES_ENABLED_DIR, NGINX_SITES_AVAILABLE_DIR):
        if not os.path.isdir(directory):
            continue

        for name in os.listdir(directory):
            if name in current_config_names or (name.startswith(PRESERVED_SITE_PREFIXES)
                    and (managed_config_names is None or name not in managed_config_names)):
                continue
            if managed_config_names is not None and name not in managed_config_names:
                continue

            path = os.path.join(directory, name)
            if not _is_basaltwater_deployment_site(path):
                continue

            try:
                _remove_path(path)
            except OSError as e:
                raise RuntimeError(f"Failed to remove stale nginx config {path}: {e}") from e
            else:
                print(f"  ✓ Removed stale nginx config: {path}")


def _snapshot_deployment_sites(
    current_config_names: set[str],
    extra_paths: tuple[str, ...],
    managed_config_names: Optional[set[str]] = None,
) -> dict[str, tuple[str, object]]:
    snapshot: dict[str, tuple[str, object]] = {}
    for directory in (NGINX_SITES_AVAILABLE_DIR, NGINX_SITES_ENABLED_DIR):
        if not os.path.isdir(directory):
            continue
        for name in os.listdir(directory):
            path = os.path.join(directory, name)
            if managed_config_names is not None:
                if name not in managed_config_names:
                    continue
            elif name not in current_config_names and not _is_basaltwater_deployment_site(path):
                continue
            if os.path.islink(path):
                info = os.lstat(path)
                snapshot[path] = ("symlink", (os.readlink(path), info.st_uid, info.st_gid))
            elif os.path.isfile(path):
                snapshot[path] = ("file", _read_config_file(path))
    for path in extra_paths:
        if os.path.islink(path):
            raise ValueError(f"Managed TLS file must not be a symlink: {path}")
        if os.path.lexists(path):
            snapshot[path] = ("file", _read_config_file(path))
    return snapshot


def _restore_deployment_sites(
    snapshot: dict[str, tuple[str, object]],
    current_config_names: set[str],
    extra_paths: tuple[str, ...],
) -> None:
    errors = []

    def attempt(path, action):
        try:
            action()
        except Exception as exc:
            errors.append(f"{path}: {type(exc).__name__}")

    desired_paths = {
        os.path.join(directory, name)
        for directory in (NGINX_SITES_ENABLED_DIR, NGINX_SITES_AVAILABLE_DIR)
        for name in current_config_names
    } | set(extra_paths)
    for path in sorted(desired_paths - snapshot.keys()):
        attempt(path, lambda path=path: _remove_path(path))
    # Restore regular files before enabling links; each file replacement is
    # durable and does not first delete its current contents.
    for path, (kind, value) in sorted(snapshot.items()):
        if kind == "file":
            content, mode, uid, gid = value
            attempt(path, lambda path=path, content=content, mode=mode, uid=uid, gid=gid:
                    write_bytes_atomic(path, content, mode=mode, uid=uid, gid=gid))
    for path, (kind, value) in sorted(snapshot.items()):
        if kind == "symlink":
            def restore_link(path=path, value=value):
                target, uid, gid = value
                _remove_path(path)
                os.symlink(target, path)
                os.lchown(path, uid, gid)
            attempt(path, restore_link)
    for directory in dict.fromkeys((NGINX_SITES_AVAILABLE_DIR, NGINX_SITES_ENABLED_DIR,
                                    *(os.path.dirname(path) for path in extra_paths))):
        if os.path.isdir(directory):
            attempt(directory, lambda directory=directory: fsync_tree(directory))
    if errors:
        raise RuntimeError("Nginx file restoration failed: " + "; ".join(errors))


def _reload_restored_sites(snapshot: dict, names: set[str], extra_paths: tuple[str, ...]) -> None:
    _restore_deployment_sites(snapshot, names, extra_paths)
    if run("nginx -t", check=False).returncode != 0:
        raise RuntimeError("Restored Nginx configuration test failed")
    run("systemctl reload nginx")
    if run("systemctl is-active --quiet nginx", check=False, capture_output=True).returncode != 0:
        raise RuntimeError("Nginx is not active after restoration")


def _self_signed_cert_path(name: str) -> PathPair:
    return (f"/etc/nginx/ssl/{name}.crt", f"/etc/nginx/ssl/{name}.key")


def certificate_matches_identity(cert_path: str, identity: str) -> bool:
    """Check that OpenSSL confirms the requested DNS name or IP address."""
    try:
        ipaddress.ip_address(identity)
    except ValueError:
        option, identity_type = "-checkhost", "Hostname"
    else:
        option, identity_type = "-checkip", "IP"
    result = run(
        f"openssl x509 -noout {option} {shlex.quote(identity)} -in {shlex.quote(cert_path)}",
        check=False,
        capture_output=True,
    )
    # OpenSSL 3.0 can return success when the name check prints a mismatch.
    return (result.returncode == 0
            and (result.stdout or "").strip() == f"{identity_type} {identity} does match certificate")


def certificate_is_usable(
    cert_path: str,
    key_path: str,
    identities: Sequence[str],
    *,
    minimum_valid_seconds: int = 86_400,
) -> bool:
    """Return whether a certificate is current, matched, and covers identities."""
    quoted_cert = shlex.quote(cert_path)
    current = run(
        f"openssl x509 -checkend {minimum_valid_seconds} -noout -in {quoted_cert}",
        check=False,
        capture_output=True,
    )
    if current.returncode != 0 or not all(certificate_matches_identity(cert_path, name) for name in identities):
        return False
    return certificate_key_matches(cert_path, key_path)


def certificate_key_matches(cert_path: str, key_path: str) -> bool:
    """Compare the two public keys even when the certificate has expired."""
    cert_public = run(
        ["openssl", "x509", "-in", cert_path, "-pubkey", "-noout"],
        check=False,
        capture_output=True,
    )
    key_public = run(
        ["openssl", "pkey", "-in", key_path, "-pubout"],
        check=False,
        capture_output=True,
    )
    return (
        cert_public.returncode == 0
        and key_public.returncode == 0
        and bool(cert_public.stdout.strip())
        and cert_public.stdout.strip() == key_public.stdout.strip()
    )


def get_ssl_cert_path(domain: Optional[str]) -> PathPair:
    """Get SSL certificate paths, preferring Let's Encrypt over self-signed."""
    cert_name = domain or 'default'
    
    if domain:
        letsencrypt_cert = f"/etc/letsencrypt/live/{domain}/fullchain.pem"
        letsencrypt_key = f"/etc/letsencrypt/live/{domain}/privkey.pem"
        if (
            os.path.exists(letsencrypt_cert)
            and os.path.exists(letsencrypt_key)
            and certificate_is_usable(
                letsencrypt_cert,
                letsencrypt_key,
                [domain],
                minimum_valid_seconds=0,
            )
        ):
            return (letsencrypt_cert, letsencrypt_key)
    
    return _self_signed_cert_path(cert_name)


def generate_self_signed_cert(
    domain: str,
    additional_identities: Sequence[str] = (),
) -> PathPair:
    """Generate self-signed SSL certificate for a domain."""
    cert_file, key_file = _self_signed_cert_path(domain)
    identities = list(dict.fromkeys((domain, *additional_identities)))

    for path in (cert_file, key_file):
        if os.path.lexists(path) and (os.path.islink(path) or not os.path.isfile(path)):
            raise RuntimeError(f"Refusing unsafe self-signed certificate path: {path}")
    if os.path.isfile(cert_file) and not os.path.isfile(key_file):
        raise RuntimeError(f"Restore the missing self-signed private key for {cert_file} before renewal")

    if (
        os.path.exists(cert_file)
        and os.path.exists(key_file)
        and certificate_is_usable(
            cert_file,
            key_file,
            identities,
            minimum_valid_seconds=30 * 24 * 60 * 60,
        )
    ):
        return (cert_file, key_file)
    
    cert_dir = os.path.dirname(cert_file)
    run(f"mkdir -p {cert_dir}")
    subject_alt_names: list[str] = []
    for identity in identities:
        try:
            ipaddress.ip_address(identity)
        except ValueError:
            subject_alt_names.append(f"DNS:{identity}")
        else:
            subject_alt_names.append(f"IP:{identity}")
    subject_alt_name = ",".join(subject_alt_names)
    request = (f"openssl req -x509 -nodes -days 365 -subj {shlex.quote(f'/CN={domain}')} "
               f"-addext {shlex.quote(f'subjectAltName={subject_alt_name}')}")
    if os.path.isfile(key_file) and not is_dry_run():
        # Directly self-signed listeners have no stable CA. Keep their identity
        # across ordinary reissues and leave the working leaf intact on error.
        info = os.lstat(key_file)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o077
                or info.st_uid != os.geteuid()):
            raise RuntimeError(f"Refusing unsafe self-signed certificate pair: {cert_file}")
        if os.path.isfile(cert_file):
            if not certificate_key_matches(cert_file, key_file):
                raise RuntimeError(f"Self-signed certificate key mismatch: {cert_file}")
            run(["openssl", "verify", "-no_check_time", "-check_ss_sig", "-trusted", cert_file, cert_file],
                capture_output=True)
        with tempfile.TemporaryDirectory(prefix=".renew-", dir=cert_dir) as staging:
            candidate = os.path.join(staging, "server.crt")
            run(f"{request} -key {shlex.quote(key_file)} -out {shlex.quote(candidate)}")
            if not certificate_is_usable(candidate, key_file, identities):
                raise RuntimeError(f"Renewed TLS certificate failed validation: {cert_file}")
            write_bytes_atomic(cert_file, Path(candidate).read_bytes(), mode=0o644)
        return (cert_file, key_file)
    run(f"{request} -newkey rsa:2048 -keyout {shlex.quote(key_file)} -out {shlex.quote(cert_file)}")
    if not certificate_is_usable(cert_file, key_file, identities):
        raise RuntimeError(f"Generated TLS certificate failed validation: {cert_file}")

    return (cert_file, key_file)


class _StaticVariables(NamedTuple):
    """Per-site Nginx variables shared by every static location."""

    cache_control: str
    hsts: str
    spa_entry: str


def _make_static_maps(domain_slug: str) -> tuple[str, _StaticVariables]:
    """Define cache, HSTS and SPA fallback behavior for one site's static files."""
    from lib.nginx_validation import IMMUTABLE_PATHS

    # Keep identifiers valid and short enough for Nginx's default hash buckets.
    # Hash the original slug so replacing punctuation cannot alias site names.
    token = hashlib.sha256(domain_slug.encode("utf-8")).hexdigest()[:16]
    names = _StaticVariables(f"$assets_cc_{token}", f"$static_hsts_{token}", f"$spa_entry_{token}")

    # Pages and fixed-name assets revalidate so a release is visible at once.
    # Only names that change with their content are kept without asking again:
    # framework build directories, the opt-in _immutable directory, and hex
    # digests of at least eight characters with both letters and digits.
    # A missing script or style must stay a 404. Answering it with the SPA page
    # makes browsers report a MIME error after a release removes old chunks.
    rules = "\n".join(
        f'    "~{"*" if pattern.flags & re.IGNORECASE else ""}{pattern.pattern}" "{_IMMUTABLE}";'
        for pattern in IMMUTABLE_PATHS
    )
    maps = fr"""
map $uri {names.cache_control} {{
    default "no-cache";
{rules}
}}

map $scheme {names.hsts} {{
    default "";
    https "{_HSTS}";
}}

map $uri {names.spa_entry} {{
    default index.html;
    "~/_immutable/" .missing-asset;
    "~*\.(?:js|mjs|css|map|wasm|woff2?|ttf|otf)$" .missing-asset;
}}
"""
    return maps, names


def _make_proxy_location(path: str, port: int, comment: str, enable_websocket: bool = False,
                        forwarded_proto: str = "$scheme", enable_path_redirect: bool = True,
                        preserve_path: bool = False, pending_checks: Optional[str] = None) -> str:
    """Generate a proxy_pass location block."""
    slash = "" if preserve_path or path == "/" else "/"
    
    content = [
        f"        proxy_pass http://127.0.0.1:{port}{slash};",
        "        proxy_set_header Host $host;",
        "        proxy_set_header X-Real-IP $remote_addr;",
        "        proxy_set_header X-Forwarded-For $remote_addr;",
        f"        proxy_set_header X-Forwarded-Proto {forwarded_proto};",
        "",
        "        # Performance optimizations for dynamic backends",
        "        proxy_buffering on;",
        "        proxy_intercept_errors off;"
    ]
    
    if pending_checks:
        # Nginx evaluates rewrite directives before the proxy content handler.
        # Always stat the active tree, even on hosts that cache file lookups.
        content.extend([
            "        open_file_cache off;",
            f"        if (-f {pending_checks}) {{ return 503; }}",
        ])
    if enable_websocket:
        content.extend([
            "",
            "        # WebSocket support for Vite HMR",
            "        proxy_http_version 1.1;",
            "        proxy_set_header Upgrade $http_upgrade;",
            "        proxy_set_header Connection \"upgrade\";"
        ])
    else:
        content.extend([
            "",
            "        # Keepalive for backend connections",
            "        proxy_http_version 1.1;",
            "        proxy_set_header Connection \"\";"
        ])

    body = "\n".join(content)
    
    if path == "/":
        return f"""    {comment}
    location / {{
{body}
    }}"""
    else:
        exact_location = f"""    # Redirect {path} to {path}/
    location = {path} {{
        return 301 {path}/;
    }}""" if enable_path_redirect else f"""    # Proxy exact {path} without redirect
    location = {path} {{
{body}
    }}"""
        return f"""    {comment}
    location {path}/ {{
{body}
    }}

{exact_location}"""


def _make_tunnel_proto_map(domain_slug: str) -> tuple[str, str]:
    """Honor the edge scheme only on cloudflared's loopback connection."""
    token = hashlib.sha256(domain_slug.encode("utf-8")).hexdigest()[:16]
    variable = f"$origin_proto_{token}"
    # realip_remote_addr keeps the TCP peer even when CF-Connecting-IP
    # restores remote_addr to the visitor. Direct clients cannot assert TLS.
    mapping = f'''
map "$realip_remote_addr:$http_x_forwarded_proto" {variable} {{
    default $scheme;
    "127.0.0.1:https" https;
    "::1:https" https;
}}
'''
    return mapping, variable


def _make_static_location(path: str, serve_path: str, index_file: str, try_files: str, comment: str,
                         variables: _StaticVariables, not_found_name: str) -> str:
    """Serve static files, using the site's own 404.html or 404.htm when it has one."""
    directive = "root" if path == "/" else "alias"
    prefix = "/" if path == "/" else path.rstrip("/") + "/"
    directory = serve_path.rstrip("/") + "/"
    redirect = "" if path == "/" else f"""    location = {path.rstrip('/')} {{
        return 301 {prefix}$is_args$args;
    }}

"""
    # One add_header hides every inherited one, so repeat the baseline here.
    headers = f"""        add_header X-Content-Type-Options "nosniff" always;
        add_header Referrer-Policy "strict-origin-when-cross-origin" always;
        add_header Strict-Transport-Security {variables.hsts} always;"""

    # Named locations accept root but not alias; root suits subpaths too because
    # the 404 filename is resolved without the site's URL prefix.
    return redirect + f"""    {comment}
    location {prefix} {{
        {directive} {directory};
        index {index_file};
        autoindex off;
        disable_symlinks on;
        charset utf-8;
        try_files {try_files};
        error_page 404 {not_found_name};
        add_header Cache-Control {variables.cache_control};
{headers}
    }}

    location {not_found_name} {{
        internal;
        root {directory};
        disable_symlinks on;
        charset utf-8;
        try_files /404.html /404.htm =404;
        add_header Cache-Control "no-cache" always;
{headers}
    }}"""


def _make_godot_location(path: str, serve_path: str) -> str:
    """Serve a complete Godot export without SPA fallback or immutable caching."""
    from lib.nginx_validation import validate_nginx_path

    validate_nginx_path(path)
    validate_nginx_path(serve_path)
    prefix = "/" if path == "/" else path.rstrip("/") + "/"
    directive = "root" if prefix == "/" else "alias"
    directory = serve_path.rstrip("/") + "/"
    redirect = "" if prefix == "/" else f"""    location = {path.rstrip('/')} {{
        return 301 {prefix};
    }}
"""
    # No nested add_header blocks: isolation must cover HTML, workers and errors.
    # Do not use ^~: the server's dotfile deny regex must still win.
    return redirect + f"""    # Godot web export: fixed filenames must revalidate together
    location {prefix} {{
        {directive} {directory};
        index index.html;
        autoindex off;
        disable_symlinks on;
        types {{
            text/html html;
            application/javascript js;
            application/wasm wasm;
            application/json json;
            application/manifest+json webmanifest;
            image/png png;
            image/svg+xml svg;
            text/css css;
            text/plain txt md;
        }}
        default_type application/octet-stream;
        expires off;
        add_header Cache-Control "no-cache" always;
        add_header Cross-Origin-Opener-Policy "same-origin" always;
        add_header Cross-Origin-Embedder-Policy "require-corp" always;
        add_header Strict-Transport-Security "{_HSTS}" always;
    }}"""


_HIDDEN_FILES = """    location ~ "/\\.(?!well-known/)" {
        deny all;
        access_log off;
        log_not_found off;
    }"""


def _static_route(path: str, directory: str, spa: bool, variables: _StaticVariables, index: int) -> str:
    location = path.rstrip("/") or "/"
    try_files = "$uri $uri.html $uri.htm $uri/ =404"
    if spa:
        # Client-side routes load the entry page. Missing code stays a 404.
        prefix = path.rstrip("/") + "/"
        try_files = f"$uri $uri.html $uri/ {prefix}{variables.spa_entry} =404"
    return _make_static_location(location, directory, "index.html index.htm", try_files,
                                 f"# Static site for {path}", variables, f"@not_found_{index}")


def static_rehearsal_config(root: str, mount: str, spa: bool) -> str:
    """Serve just the staged output using the deployment's static rules on a private socket."""
    from lib.nginx_validation import validate_nginx_path

    root = validate_nginx_path(root)
    mount = validate_nginx_path(mount)
    maps, variables = _make_static_maps("rehearsal")
    route = _static_route(mount, f"{root}/site", spa, variables, 0)
    # Reuse only compression directives from the packaged template. Its listeners,
    # system paths and includes belong to the installed server.
    template = Path(__file__).resolve().parents[1] / "web/config/nginx.conf.template"
    gzip = "\n".join(line for line in template.read_text(encoding="utf-8").splitlines()
                     if line.strip().startswith(("gzip ", "gzip_")))
    return f"""daemon off;
master_process off;
pid {root}/nginx.pid;
error_log stderr;
events {{}}
http {{
    access_log off;
    default_type application/octet-stream;
    client_body_temp_path {root}/body;
    proxy_temp_path {root}/proxy;
    fastcgi_temp_path {root}/fastcgi;
    uwsgi_temp_path {root}/uwsgi;
    scgi_temp_path {root}/scgi;
{gzip}
{maps}
server {{
    listen unix:{root}/http.sock;
    absolute_redirect off;
    root {root}/empty;
{_MIME_TYPES}
    location ^~ /.well-known/acme-challenge/ {{ return 404; }}
{route}
{_HIDDEN_FILES}
}}
}}
"""


def generate_merged_nginx_config(
    domain: Optional[str],
    deployments: Deployments,
    is_default: bool = False,
    enable_https_redirect: bool = True,
    disable_symlinks: bool = False,
) -> str:
    """Generate a merged nginx configuration for multiple deployments on the same domain."""
    from lib.nginx_validation import validate_nginx_path

    cert_file, key_file = get_ssl_cert_path(domain)
    server_name_directive = f"server_name {domain};" if domain else "server_name _;"
    default_server = " default_server" if is_default else ""
    symlink_policy = '\n    disable_symlinks on;' if disable_symlinks else ''
    # Relative redirects preserve the visitor's scheme, hostname and port.
    redirect_policy = '\n    absolute_redirect off;' if not enable_https_redirect else ''
    
    domain_slug = _config_name_for_domain(domain)
    maps, static_variables = _make_static_maps(domain_slug)
    forwarded_proto = "$scheme"
    if not enable_https_redirect:
        proto_map, forwarded_proto = _make_tunnel_proto_map(domain_slug)
        maps += proto_map
    enable_path_redirect = enable_https_redirect
    
    sorted_deployments = sorted(deployments, key=lambda d: len(d['path']), reverse=True)
    
    locations: StrList = []
    
    locations.append("""    location ^~ /.well-known/acme-challenge/ {
        root /var/www/letsencrypt;
    }""")
    
    for index, dep in enumerate(sorted_deployments):
        path = dep['path']
        validate_nginx_path(path)
        location_path = path.rstrip('/') if path != '/' else '/'
        
        if dep.get("target_maintenance") is True:
            paused = [location_path]
            if location_path != "/":
                paused = ["= " + location_path, location_path + "/"]
            locations.extend(f"    location {item} {{ return 503; }}" for item in paused)
        elif dep['needs_proxy']:
            backend_port = dep.get('backend_port')
            proxy_port = dep.get('proxy_port') or backend_port or 3000
            pending_checks = None
            if dep.get("project_type") == "service" and dep.get("dest_path"):
                from lib.deploy_utils import PENDING_SERVICE_CHECKS

                pending_checks = validate_nginx_path(os.path.join(dep["dest_path"], PENDING_SERVICE_CHECKS))
            locations.append(_make_proxy_location(
                location_path, proxy_port, f"# Proxy for {path}",
                forwarded_proto=forwarded_proto, enable_path_redirect=enable_path_redirect,
                preserve_path=dep.get('preserve_path', False), pending_checks=pending_checks,
            ))
        else:
            serve_path = dep['serve_path']
            validate_nginx_path(serve_path)
            if dep.get('project_type') == 'godot-web':
                locations.append(_make_godot_location(location_path, serve_path))
                continue
            project_type = dep.get('project_type', 'static')
            spa = project_type == "node" or (project_type == "static" and dep.get("spa") is True)
            locations.append(_static_route(path, serve_path, spa, static_variables, index))

    locations.append(_HIDDEN_FILES)

    acme_location = locations[0]
    http_content = f"""
{acme_location}

    location / {{
        return 301 https://$host$request_uri;
    }}
""" if enable_https_redirect else f"""
{chr(10).join(locations)}
"""

    main_config = f"""server {{
    listen 80{default_server};
    listen [::]:80{default_server};

    {server_name_directive}{symlink_policy}{redirect_policy}
{_MIME_TYPES}
{http_content}
}}

server {{
    listen 443 ssl{default_server};
    listen [::]:443 ssl{default_server};
    http2 on;

    {server_name_directive}{symlink_policy}
{_MIME_TYPES}

    ssl_certificate {cert_file};
    ssl_certificate_key {key_file};
    ssl_protocols {SSL_PROTOCOLS};
    ssl_prefer_server_ciphers on;
    ssl_ciphers {SSL_CIPHERS};

    add_header Strict-Transport-Security "{_HSTS}" always;

{chr(10).join(locations)}
}}
"""
    
    return "\n".join([GENERATED_CONFIG_MARKER, maps, main_config])


def _write_nginx_sites_for_groups(
    grouped_deployments: dict[Optional[str], Deployments],
    enable_https_redirect: bool = True,
    managed_config_names: Optional[set[str]] = None,
    site_owner: str = "deployment",
) -> None:
    """Create nginx site configurations for grouped deployments."""
    
    run("mkdir -p /var/www/letsencrypt/.well-known/acme-challenge")
    for directory in (NGINX_SITES_AVAILABLE_DIR, NGINX_SITES_ENABLED_DIR):
        os.makedirs(directory, exist_ok=True)
    current_config_names = {_config_name_for_domain(domain, site_owner) for domain in grouped_deployments}
    _reconcile_deployment_sites(current_config_names, managed_config_names)
    
    for domain, deployments in grouped_deployments.items():
        cert_domain = domain or 'default'
        generate_self_signed_cert(cert_domain)
        
        config_name = _config_name_for_domain(domain, site_owner)

        config_file = os.path.join(NGINX_SITES_AVAILABLE_DIR, config_name)
        
        is_default = (domain is None)
        
        config_content = generate_merged_nginx_config(
            domain, deployments, is_default, enable_https_redirect=enable_https_redirect
        )
        
        try:
            write_bytes_atomic(config_file, config_content.encode("utf-8"), mode=0o644)
        except PermissionError as e:
            raise PermissionError(f"Failed to write nginx config to {config_file}: {e}") from e
        
        print(f"  ✓ Created nginx config: {config_file}")
        
        enabled_link = os.path.join(NGINX_SITES_ENABLED_DIR, config_name)
        if os.path.lexists(enabled_link) and (
            not os.path.islink(enabled_link) or os.path.realpath(enabled_link) != config_file
        ):
            _remove_path(enabled_link)

        if not os.path.lexists(enabled_link):
            os.symlink(config_file, enabled_link)
            print(f"  ✓ Enabled nginx site: {config_name}")


def nginx_operation_path() -> str:
    """Return the marker that stays behind when a site change needs recovery."""
    return os.path.join(os.path.dirname(NGINX_SITES_AVAILABLE_DIR), ".basaltwater-nginx-operation.json")


def create_nginx_sites_for_groups(
    grouped_deployments: dict[Optional[str], Deployments],
    enable_https_redirect: bool = True,
    *,
    managed_domains: Optional[set[Optional[str]] | list[Optional[str]]] = None,
    site_owner: str = "deployment",
    while_paused: Callable[[], None] | None = None,
) -> None:
    """Reconcile sites, or temporarily serve maintenance routes around a callback.

    The callback runs only after the previous workers have drained. Its
    ordinary failures may restore the original routes. A callback must raise
    NginxPauseRecoveryRequired when the release state cannot be confirmed.
    """
    if not isinstance(grouped_deployments, dict):
        raise ValueError("Nginx deployment groups must be a mapping")
    # Carry service ownership through the shared SSL regeneration path too.
    owners = {dep.get("nginx_site_owner", site_owner)
              for group in grouped_deployments.values() for dep in group}
    if owners == {"webhook"}:
        site_owner = "webhook"
    elif owners - {site_owner}:
        raise ValueError("Nginx groups must have one site owner")
    if site_owner not in {"deployment", "webhook"}:
        raise ValueError("Unknown Nginx site owner")
    if site_owner == "webhook" and managed_domains is None:
        raise ValueError("Webhook reconciliation requires explicit managed domains")
    has_paused_routes = any(dep.get("target_maintenance") is True
                            for group in grouped_deployments.values() for dep in group)
    if has_paused_routes != (while_paused is not None) or (has_paused_routes and (
            not callable(while_paused) or managed_domains is None or site_owner != "deployment")):
        raise ValueError("Temporary Nginx maintenance needs explicit deployment routes")
    for domain in grouped_deployments:
        if domain is not None and (not isinstance(domain, str) or not validate_host(domain)):
            raise ValueError("Nginx deployment domain must be a valid host")
    managed_domain_values: Optional[list[Optional[str]]] = None
    if managed_domains is not None:
        if not isinstance(managed_domains, (set, list)):
            raise ValueError("managed_domains must be a set or list of literal domains")
        managed_domain_values = list(managed_domains)
        for domain in managed_domain_values:
            if domain is not None and (not isinstance(domain, str) or not validate_host(domain)):
                raise ValueError("Managed Nginx domain must be a valid host or None")
        if len(set(managed_domain_values)) != len(managed_domain_values):
            raise ValueError("managed_domains must not contain duplicate domains")
        outside_scope = set(grouped_deployments) - set(managed_domain_values)
        if outside_scope:
            raise ValueError("Every Nginx deployment domain must be in managed_domains")
    for directory in (NGINX_SITES_AVAILABLE_DIR, NGINX_SITES_ENABLED_DIR):
        validate_filesystem_path(directory)
        if os.path.islink(directory):
            raise ValueError(f"Nginx site directory must not be a symlink: {directory}")
    current_config_names = {_config_name_for_domain(domain, site_owner) for domain in grouped_deployments}
    if len(current_config_names) != len(grouped_deployments):
        raise ValueError("Nginx deployment domains produce duplicate configuration names")
    managed_config_names = None
    snapshot_domains = list(grouped_deployments)
    if managed_domain_values is not None:
        managed_config_names = {_config_name_for_domain(domain, site_owner) for domain in managed_domain_values}
        if len(managed_config_names) != len(managed_domain_values):
            raise ValueError("Managed Nginx domains produce duplicate configuration names")
        if site_owner == "deployment" and any(name.startswith(PRESERVED_SITE_PREFIXES) for name in managed_config_names):
            raise ValueError("Managed Nginx domain conflicts with a prefix-owned Nginx site")
        snapshot_domains = managed_domain_values
    if site_owner == "webhook":
        # Migrate only the old generated webhook proxy, never a same-domain
        # application. Include it in the transaction's snapshot and removal.
        for domain in snapshot_domains:
            legacy = _config_name_for_domain(domain)
            for directory in (NGINX_SITES_AVAILABLE_DIR, NGINX_SITES_ENABLED_DIR):
                candidate = os.path.join(directory, legacy)
                if not os.path.lexists(candidate):
                    continue
                content = _read_config_file(os.path.realpath(candidate))[0].decode("utf-8")
                if (GENERATED_CONFIG_MARKER in content
                        and f"server_name {domain};" in content
                        and "proxy_pass http://127.0.0.1:8765;" in content):
                    managed_config_names.add(legacy)
    extra_paths = tuple(path for domain in snapshot_domains for path in _self_signed_cert_path(domain or "default"))
    for path in extra_paths:
        validate_filesystem_path(path)
        if os.path.islink(os.path.dirname(path)):
            raise ValueError(f"Managed TLS directory must not be a symlink: {os.path.dirname(path)}")
    if is_dry_run():
        print("  [DRY-RUN] Would reconcile and reload deployment Nginx sites")
        return
    store = OperationStateStore(nginx_operation_path())
    record = None
    backup_dir = ""
    resolved = False
    modified = False
    try:
        record = store.begin("nginx-reconciliation", NGINX_SITES_AVAILABLE_DIR, "staging")
        try:
            _assert_managed_config_names(current_config_names, site_owner)
            # The apply path requires reload, so refuse an inactive/uninspectable
            # daemon before changing files rather than trying to start it.
            if run("systemctl is-active --quiet nginx", check=False, capture_output=True).returncode != 0:
                raise RuntimeError("Nginx must be active before reconciling deployment sites")
            snapshot = _snapshot_deployment_sites(
                current_config_names, extra_paths, managed_config_names,
            )
            backup_dir = tempfile.mkdtemp(prefix=".basaltwater-nginx-", dir=os.path.dirname(store.path))
            paths = set(snapshot) | set(extra_paths) | {
                os.path.join(directory, name)
                for directory in (NGINX_SITES_AVAILABLE_DIR, NGINX_SITES_ENABLED_DIR)
                for name in current_config_names
            }
            previous = {}
            for path in sorted(paths):
                if path not in snapshot:
                    previous[path] = None
                    continue
                kind, value = snapshot[path]
                if kind == "symlink":
                    target, uid, gid = value
                    previous[path] = dict(kind=kind, target=target, uid=uid, gid=gid)
                else:
                    content, mode, uid, gid = value
                    previous[path] = dict(kind=kind, content_base64=base64.b64encode(content).decode("ascii"),
                                          mode=mode, uid=uid, gid=gid)
            write_json_atomic(os.path.join(backup_dir, "previous.json"), previous, mode=0o600)
            context = {
                "backup_dir": backup_dir,
                "config_names": sorted(current_config_names),
                "managed_config_names": (
                    sorted(managed_config_names) if managed_config_names is not None else None
                ),
            }
            store.transition(record.operation_id, "applying", context=context)
            modified = True
            _write_nginx_sites_for_groups(
                grouped_deployments,
                enable_https_redirect=enable_https_redirect,
                managed_config_names=managed_config_names,
                site_owner=site_owner,
            )
            for directory in dict.fromkeys((NGINX_SITES_AVAILABLE_DIR, NGINX_SITES_ENABLED_DIR,
                                            *(os.path.dirname(path) for path in extra_paths))):
                if os.path.isdir(directory):
                    fsync_tree(directory)
            store.transition(record.operation_id, "verifying")
            if run("nginx -t", check=False).returncode != 0:
                raise RuntimeError("nginx configuration test failed")
            if while_paused is None:
                run("systemctl reload nginx")
            else:
                _reload_for_maintenance()
            if run("systemctl is-active --quiet nginx", check=False, capture_output=True).returncode != 0:
                raise RuntimeError("Nginx is not active after reload")
            if while_paused is not None:
                store.transition(record.operation_id, "routes-paused")
                try:
                    while_paused()
                except Exception:
                    raise
                except BaseException as exc:
                    raise NginxPauseRecoveryRequired("Activation was interrupted with Nginx routes paused") from exc
                store.transition(record.operation_id, "restoring-routes")
                _reload_restored_sites(snapshot, current_config_names, extra_paths)
            store.complete(record.operation_id)
            resolved = True
        except NginxPauseRecoveryRequired:
            store.transition(record.operation_id, "recovery", status="recovery_required")
            raise
        except BaseException as error:
            errors = []
            try:
                store.transition(record.operation_id, "rolling-back")
            except Exception as exc:
                errors.append(type(exc).__name__)
            if modified:
                try:
                    _reload_restored_sites(snapshot, current_config_names, extra_paths)
                except BaseException as exc:
                    errors.append(type(exc).__name__)
            if errors:
                try:
                    store.transition(record.operation_id, "recovery", status="recovery_required",
                                     context={"backup_dir": backup_dir, "errors": errors})
                except Exception:
                    pass
                raise RuntimeError(f"Nginx recovery was incomplete; inspect {store.path} and {backup_dir}") from error
            store.complete(record.operation_id, outcome="rolled_back" if modified else "failed")
            resolved = True
            raise
    finally:
        store.close()
        if backup_dir and resolved:
            try:
                shutil.rmtree(backup_dir)
            except OSError as exc:
                print(f"  ⚠ Nginx snapshot cleanup failed at {backup_dir}: {exc}")
    print("  ✓ nginx reloaded")
