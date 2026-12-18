"""Pinned client CA installers and browser-specific trust enrollment."""

from __future__ import annotations

import argparse
from functools import cache
import hashlib
import html
import ipaddress
import os
from pathlib import Path
import re
import shlex
import sys
import urllib.parse


SOURCE_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if SOURCE_ROOT not in sys.path:
    sys.path.insert(0, SOURCE_ROOT)

from common.service_tools.web_panel_ca_ui import SCRIPT as CA_SCRIPT
from lib.config import WEB_PANEL_CA_HTTP_PORT
from lib.validation import validate_network_ip
from lib.validators import validate_host, validate_username


_SCRIPT_DIR = Path(__file__).with_name("ca_install")
INSTALL_PLATFORMS = ("debian", "arch", "fedora", "macos", "windows")
INSTALL_BROWSERS = ("system", "chromium", "firefox")
_LINUX_PLATFORMS = frozenset(INSTALL_PLATFORMS[:3])
_PLATFORMS = (
    ("debian", "Debian / Ubuntu", '  sudo install -Dm0644 "$certificate" /usr/local/share/ca-certificates/basaltwater-ca.crt\n  sudo update-ca-certificates'),
    ("arch", "Arch Linux / CachyOS", '  sudo install -Dm0644 "$certificate" /etc/ca-certificates/trust-source/anchors/basaltwater-ca.crt\n  sudo update-ca-trust extract'),
    ("fedora", "Fedora / RHEL", '  sudo install -Dm0644 "$certificate" /etc/pki/ca-trust/source/anchors/basaltwater-ca.crt\n  sudo update-ca-trust extract'),
    ("macos", "macOS", ""), ("windows", "Windows PowerShell", ""),
)
# Proxmox hosts have no basaltwater-web command; run the checked-out module.
PROXMOX_INSTALL_PROGRAM = "python3 -I /opt/basaltwater/common/service_tools/web_panel_ca_install.py"
MAX_CERTIFICATE_BYTES = 64 * 1024
# Public enrollment page: Nginx serves it without sign-in and as each 401 body.
PUBLIC_TRUST_PATH = "/trust"
# One certificate with LF line endings: safe inside a quoted heredoc and
# PowerShell single-quoted strings, and byte-identical once written back.
_PEM_CERTIFICATE = re.compile(
    r"-----BEGIN CERTIFICATE-----\n(?:[A-Za-z0-9+/=]{1,76}\n){1,1000}-----END CERTIFICATE-----\n"
)
_DOWNLOAD_NOTE = "Confirm this expected file hash independently over SSH or the host console."
_SSH_NOTE = "SSH delivered this certificate. The hash check confirms an exact copy."


@cache
def _script_source(name: str) -> str:
    return (_SCRIPT_DIR / name).read_text(encoding="utf-8").rstrip()


def certificate_download_ip(*identities: object) -> str | None:
    """Select the first IP usable as a certificate URL on a separate device."""
    for identity in identities:
        if not isinstance(identity, str) or "%" in identity:
            continue
        try:
            address = ipaddress.ip_address(validate_network_ip(identity))
        except ValueError:
            continue
        if not (address.is_loopback or address.is_unspecified or address.is_link_local or address.is_multicast):
            return str(address)
    return None


def ssh_target_host(*candidates: object) -> str | None:
    """Select the first host name or IP that a separate device can use for SSH."""
    for candidate in candidates:
        if not isinstance(candidate, str) or "%" in candidate:
            continue
        try:
            ipaddress.ip_address(candidate)
        except ValueError:
            if validate_host(candidate) and candidate.lower().rstrip(".") != "localhost":
                return candidate
            continue
        if address := certificate_download_ip(candidate):
            return address
    return None


def certificate_ip_url(url: str, fallback_ip: object) -> str | None:
    """Return the same certificate URL at a distinct IP address."""
    parsed = urllib.parse.urlsplit(url)
    address = certificate_download_ip(fallback_ip)
    if not address or address == certificate_download_ip(parsed.hostname):
        return None
    authority = f"[{address}]" if ":" in address else address
    if parsed.port is not None:
        authority = f"{authority}:{parsed.port}"
    return parsed._replace(netloc=authority).geturl()


def _install_commands(platform: str, fingerprint: str) -> str:
    commands = next(commands for key, _label, commands in _PLATFORMS if key == platform)
    # A client can enroll several independent VM roots without replacing one.
    return commands.replace("basaltwater-ca.crt", f"basaltwater-ca-{fingerprint}.crt")


def _certificate_lines(certificate: bytes) -> list[str]:
    if len(certificate) > MAX_CERTIFICATE_BYTES or not _PEM_CERTIFICATE.fullmatch(
        certificate.decode("ascii", errors="replace")
    ):
        raise ValueError("The CA file must contain exactly one PEM certificate with LF line endings")
    return certificate.decode("ascii").splitlines()


def _linux_trust_script(
    fingerprint: str,
    download_url: str,
    install_commands: str,
    *,
    fallback_url: str | None = None,
    local_file: bool = False,
    macos: bool = False,
    embedded: list[str] | None = None,
) -> str:
    note = _DOWNLOAD_NOTE
    if embedded is not None:
        note = _SSH_NOTE
        source = "  cat > \"$temporary\" <<'BASALTWATER_CA'\n" + "\n".join(embedded) + "\nBASALTWATER_CA"
    elif local_file:
        source = _script_source("file.sh")
    else:
        protocol = urllib.parse.urlsplit(download_url).scheme
        urls = " ".join(shlex.quote(url) for url in (download_url, fallback_url) if url)
        source = (_script_source("download.sh")
                  .replace("@PROTOCOL@", protocol)
                  .replace("@WGET_HTTPS@", "--https-only " if protocol == "https" else "")
                  .replace("@URLS@", urls))
    checksum = "shasum -a 256" if macos else "sha256sum"
    return (_script_source("install.sh")
            .replace(_DOWNLOAD_NOTE, note)
            .replace("@FINGERPRINT@", fingerprint)
            .replace("@CHECKSUM@", checksum)
            .replace("  # @INSTALL@", install_commands)
            .replace("  # @DOWNLOAD@", source))


def _macos_trust_script(
    fingerprint: str, download_url: str, *, fallback_url: str | None = None, local_file: bool = False,
    embedded: list[str] | None = None,
) -> str:
    return _linux_trust_script(
        fingerprint, download_url,
        '  sudo security add-trusted-cert -d -r trustRoot \\\n    -k /Library/Keychains/System.keychain "$certificate"',
        fallback_url=fallback_url, local_file=local_file, macos=True, embedded=embedded,
    )


def _windows_trust_script(
    fingerprint: str, download_url: str, *, fallback_url: str | None = None, local_file: bool = False,
    embedded: list[str] | None = None,
) -> str:
    note = _DOWNLOAD_NOTE
    if embedded is not None:
        note = _SSH_NOTE
        source = ("    $CertificateLines = @(\n" + "".join(f"      '{line}'\n" for line in embedded) +
                  "    )\n    [System.IO.File]::WriteAllText($Temporary, (($CertificateLines -join \"`n\") + \"`n\"),"
                  " [System.Text.Encoding]::ASCII)")
    elif local_file:
        source = _script_source("file.ps1")
    else:
        urls = ", ".join("'" + url.replace("'", "''") + "'" for url in (download_url, fallback_url) if url)
        source = _script_source("download.ps1").replace("'@URLS@'", urls)
    return (_script_source("install.ps1")
            .replace(_DOWNLOAD_NOTE, note)
            .replace("@FINGERPRINT@", fingerprint)
            .replace("    # @DOWNLOAD@", source))


def _validate_install_choice(platform: str, browser: str) -> None:
    if platform not in INSTALL_PLATFORMS:
        raise ValueError(f"Unsupported certificate platform: {platform}")
    if browser not in INSTALL_BROWSERS:
        raise ValueError(f"Unsupported certificate browser: {browser}")
    if browser != "system" and platform not in _LINUX_PLATFORMS:
        raise ValueError("Browser-specific certificate stores apply only to Linux")


def ssh_install_script(certificate: bytes, platform: str, browser: str = "system") -> str:
    """Render an installer that embeds the CA file sent over an authenticated SSH session."""
    _validate_install_choice(platform, browser)
    lines = _certificate_lines(certificate)
    fingerprint = hashlib.sha256(certificate).hexdigest()
    if platform == "windows":
        return _windows_trust_script(fingerprint, "", embedded=lines) + "\n"
    if platform == "macos":
        return _macos_trust_script(fingerprint, "", embedded=lines) + "\n"
    commands = _install_commands(platform, fingerprint)
    return _linux_trust_script(
        fingerprint, "", _browser_commands(browser, commands), embedded=lines,
    ) + "\n"


def ssh_install_command(
    host: str, platform: str, browser: str = "system", *, username: str | None = None, proxmox: bool = False,
) -> str:
    """Return a one-line client command that fetches and runs ssh_install_script."""
    _validate_install_choice(platform, browser)
    if not validate_host(host):
        validate_network_ip(host, "SSH host")
    if username is not None and not validate_username(username):
        raise ValueError("Invalid SSH username")
    # A public page cannot know the visitor's account; a placeholder is explicit.
    user = "root" if proxmox else username or "USER"
    program = PROXMOX_INSTALL_PROGRAM if proxmox else "basaltwater-web ca"
    options = f" --install-script {platform}" + (f" --browser {browser}" if browser != "system" else "")
    runner = "Out-String | Invoke-Expression" if platform == "windows" else "sh"
    # -n keeps ssh off the terminal that sudo and ssh prompts read.
    return f"ssh -n {user}@{host} {program}{options} | {runner}"


def _certificate_scripts(
    fingerprint: str,
    download_url: str,
    *,
    fallback_ip: object = None,
    ssh_host: str | None = None,
    ssh_username: str | None = None,
    proxmox: bool = False,
) -> str:
    """Render reviewed scripts as inert templates, with a usable no-JS fallback."""
    if len(fingerprint) != 64 or any(char not in "0123456789abcdef" for char in fingerprint):
        raise ValueError("Expected a lowercase SHA-256 file hash")
    parsed = urllib.parse.urlsplit(download_url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("Expected a valid HTTPS certificate download host")
    if not validate_host(parsed.hostname):
        validate_network_ip(parsed.hostname, "certificate download host")
    host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    http_url = f"http://{host}:{WEB_PANEL_CA_HTTP_PORT}/basaltwater-ca.crt"
    http_fallback = certificate_ip_url(http_url, fallback_ip)
    https_fallback = certificate_ip_url(download_url, fallback_ip)
    templates: list[str] = []
    fallback: dict[str, list[str]] = {"ssh": [], "http": [], "file": []}
    for key, label, _ in _PLATFORMS:
        commands = _install_commands(key, fingerprint)
        if ssh_host:
            for shell in ("powershell",) if key == "windows" else ("posix", "fish"):
                for browser in INSTALL_BROWSERS:
                    client = browser if key in _LINUX_PLATFORMS else "system"
                    command = ssh_install_command(ssh_host, key, client, username=ssh_username, proxmox=proxmox)
                    templates.append(f'<template data-platform="{key}" data-method="ssh" data-shell="{shell}" data-browser="{browser}">{html.escape(command)}</template>')
            command = ssh_install_command(ssh_host, key, username=ssh_username, proxmox=proxmox)
            fallback["ssh"].append(f'<div class="platform-script"><h3>{label}</h3><pre><code>{html.escape(command)}</code></pre></div>')
        for method in ("http", "https", "file"):
            browser_fallback: list[str] = []
            url = http_url if method == "http" else download_url
            fallback_url = http_fallback if method == "http" else https_fallback
            local_file = method == "file"
            script = (
                _windows_trust_script(fingerprint, url, fallback_url=fallback_url, local_file=local_file) if key == "windows" else
                _macos_trust_script(fingerprint, url, fallback_url=fallback_url, local_file=local_file) if key == "macos" else
                _linux_trust_script(fingerprint, url, commands, fallback_url=fallback_url, local_file=local_file)
            )
            variants = {"powershell": script} if key == "windows" else {
                "posix": script,
                # Explicitly invoke Bash so fish never interprets POSIX syntax.
                "fish": "bash -c " + shlex.quote(script),
            }
            for shell in variants:
                for browser in ("chromium", "firefox", "system"):
                    browser_script = script
                    if key in _LINUX_PLATFORMS:
                        extra = _browser_commands(browser, commands)
                        browser_script = script.replace(commands, extra)
                    if shell == "fish":
                        browser_script = "bash -c " + shlex.quote(browser_script)
                    templates.append(f'<template data-platform="{key}" data-method="{method}" data-shell="{shell}" data-browser="{browser}">{html.escape(browser_script)}</template>')
                    if commands and method in fallback and shell == "fish" and browser != "system":
                        browser_label = "Chrome / Chromium" if browser == "chromium" else "Firefox"
                        browser_fallback.append(f'<details><summary>{browser_label}</summary><pre><code>{html.escape(browser_script)}</code></pre></details>')
            if method in fallback:
                portable = script if key == "windows" else variants["fish"]
                fallback[method].append(f'<div class="platform-script"><h3>{label}</h3><p>System trust / other app</p><pre><code>{html.escape(portable)}</code></pre>{"".join(browser_fallback)}</div>')
    fallback_attribute = ' data-trust-ip-fallback="true"' if http_fallback else ""
    ssh_option = '<option value="ssh">Over SSH · recommended</option>\n' if ssh_host else ""
    ssh_fallback = ""
    if ssh_host:
        placeholder = not proxmox and not ssh_username
        if placeholder:
            fallback_attribute += ' data-trust-ssh-placeholder="true"'
        ssh_fallback = (
            '<details open><summary>Install over SSH (recommended)</summary>'
            '<p>Run the command for your device in a local terminal. Your SSH login authenticates this '
            'machine and delivers the certificate.' +
            (' Replace <code>USER</code> with your SSH user name.' if placeholder else '') + '</p>' +
            "".join(fallback["ssh"]) +
            '<p>For Chrome / Chromium or Firefox on Linux, add <code>--browser chromium</code> or '
            '<code>--browser firefox</code> before the first <code>|</code>.</p></details>'
        )
    return f'''<div data-trust-installer{fallback_attribute}>
<div class="trust-picker" data-trust-controls hidden>
<label>Operating system<select data-trust-platform>
{''.join(f'<option value="{key}">{label}</option>' for key, label, _ in _PLATFORMS)}
</select></label>
<label>Shell<select data-trust-shell><option value="posix">Bash / zsh</option><option value="fish">fish (CachyOS default)</option></select>
<small>fish examples run the installer in Bash.</small></label>
<label>Browser<select data-trust-browser><option value="system">System trust / other app</option>
<option value="chromium">Chrome / Chromium</option><option value="firefox">Firefox</option></select>
<small>Linux browsers may use a separate certificate store.</small></label>
<label>Certificate source<select data-trust-method>
{ssh_option}<option value="http">First enrollment · HTTP + SHA-256</option>
<option value="https">Already trusted · HTTPS</option><option value="file">Local certificate file</option>
</select></label></div>
<div data-trust-selected hidden><div class="trust-script-head"><h3 data-trust-title></h3>
<button type="button" data-trust-copy>Copy script</button></div>
<p class="trust-intro" data-trust-method-note></p>
<textarea class="trust-script-output" aria-label="Certificate installation script" data-trust-output readonly spellcheck="false"></textarea>
<p class="trust-copy-status" role="status" data-trust-status></p></div>
<div data-trust-fallback>
{ssh_fallback}
<p>Linux and macOS examples invoke Bash and can be pasted into Bash, zsh, or fish.</p>
<details><summary>First enrollment over HTTP</summary>{''.join(fallback["http"])}</details>
<details><summary>Install from a local certificate file</summary>
<p>Transfer the certificate through SSH or another trusted channel. Open a terminal in the folder with <code>basaltwater-ca.crt</code>, or set the file path in the script.</p>
{''.join(fallback["file"])}</details></div>
{''.join(templates)}</div><script>{CA_SCRIPT}</script>'''


def _browser_commands(browser: str, system_commands: str) -> str:
    if browser == "firefox":
        anchor = system_commands.splitlines()[0].split()[-1]
        return system_commands + "\n  printf '%s\\n' " + shlex.quote(
            "Firefox on Linux: if the site still fails, open Settings > Privacy & Security > "
            "Certificates > View Certificates > Authorities > Import, select " + anchor +
            ", and enable trust for identifying websites. System installation alone may not enable Firefox trust."
        )
    if browser != "chromium":
        return system_commands
    return _script_source("chromium.sh") + "\n" + system_commands


def local_install_platform(os_release: str = "/etc/os-release") -> str | None:
    """Return the installer platform of the computer running setup, if supported."""
    if sys.platform == "darwin":
        return "macos"
    if sys.platform == "win32":
        return "windows"
    if not sys.platform.startswith("linux"):
        return None
    try:
        with open(os_release, encoding="utf-8") as handle:
            fields = dict(line.rstrip("\n").split("=", 1) for line in handle if "=" in line)
    except (OSError, UnicodeDecodeError):
        return None
    names = {fields.get("ID", "").strip("\"'"), *fields.get("ID_LIKE", "").strip("\"'").split()}
    for platform, family in (("arch", {"arch"}), ("fedora", {"fedora", "rhel"}), ("debian", {"debian", "ubuntu"})):
        if names & family:
            return platform
    return None


def read_certificate(path: str) -> bytes:
    """Read a bounded managed CA file for an installer."""
    with open(path, "rb") as handle:
        certificate = handle.read(MAX_CERTIFICATE_BYTES + 1)
    _certificate_lines(certificate)
    return certificate


def main(argv: list[str] | None = None) -> int:
    """Print an SSH-delivered installer for this host's managed CA (Proxmox)."""
    from common.godot_web_steps import GODOT_WEB_CA_DOWNLOAD

    parser = argparse.ArgumentParser(description="Print a client installer for this host's web panel CA")
    parser.add_argument("--install-script", choices=INSTALL_PLATFORMS, required=True, metavar="PLATFORM",
                        help="Client platform: " + ", ".join(INSTALL_PLATFORMS))
    parser.add_argument("--browser", choices=INSTALL_BROWSERS, default="system",
                        help="Also enroll this Linux browser's certificate store")
    args = parser.parse_args(argv)
    try:
        script = ssh_install_script(read_certificate(GODOT_WEB_CA_DOWNLOAD), args.install_script, args.browser)
    except FileNotFoundError:
        print("This host uses no local CA; its HTTPS endpoint needs no client certificate installation.",
              file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    sys.stdout.write(script)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
