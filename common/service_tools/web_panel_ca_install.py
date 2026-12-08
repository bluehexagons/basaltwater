"""Pinned client CA installers and browser-specific trust enrollment."""

from __future__ import annotations

from functools import cache
import html
import ipaddress
from pathlib import Path
import shlex
import urllib.parse

from common.service_tools.web_panel_ca_ui import SCRIPT as CA_SCRIPT
from lib.config import WEB_PANEL_CA_HTTP_PORT
from lib.validation import validate_network_ip
from lib.validators import validate_host


_SCRIPT_DIR = Path(__file__).with_name("ca_install")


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


def _linux_trust_script(
    fingerprint: str,
    download_url: str,
    install_commands: str,
    *,
    fallback_url: str | None = None,
    local_file: bool = False,
    macos: bool = False,
) -> str:
    if local_file:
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
            .replace("@FINGERPRINT@", fingerprint)
            .replace("@CHECKSUM@", checksum)
            .replace("  # @INSTALL@", install_commands)
            .replace("  # @DOWNLOAD@", source))


def _macos_trust_script(
    fingerprint: str, download_url: str, *, fallback_url: str | None = None, local_file: bool = False,
) -> str:
    return _linux_trust_script(
        fingerprint, download_url,
        '  sudo security add-trusted-cert -d -r trustRoot \\\n    -k /Library/Keychains/System.keychain "$certificate"',
        fallback_url=fallback_url, local_file=local_file, macos=True,
    )


def _windows_trust_script(
    fingerprint: str, download_url: str, *, fallback_url: str | None = None, local_file: bool = False,
) -> str:
    if local_file:
        source = _script_source("file.ps1")
    else:
        urls = ", ".join("'" + url.replace("'", "''") + "'" for url in (download_url, fallback_url) if url)
        source = _script_source("download.ps1").replace("'@URLS@'", urls)
    return (_script_source("install.ps1")
            .replace("@FINGERPRINT@", fingerprint)
            .replace("    # @DOWNLOAD@", source))


def _certificate_scripts(fingerprint: str, download_url: str, *, fallback_ip: object = None) -> str:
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
    platforms = (
        ("debian", "Debian / Ubuntu", '  sudo install -Dm0644 "$certificate" /usr/local/share/ca-certificates/basaltwater-ca.crt\n  sudo update-ca-certificates'),
        ("arch", "Arch Linux / CachyOS", '  sudo install -Dm0644 "$certificate" /etc/ca-certificates/trust-source/anchors/basaltwater-ca.crt\n  sudo update-ca-trust extract'),
        ("fedora", "Fedora / RHEL", '  sudo install -Dm0644 "$certificate" /etc/pki/ca-trust/source/anchors/basaltwater-ca.crt\n  sudo update-ca-trust extract'),
        ("macos", "macOS", ""), ("windows", "Windows PowerShell", ""),
    )
    templates: list[str] = []
    fallback: dict[str, list[str]] = {"http": [], "file": []}
    for key, label, commands in platforms:
        # A client can enroll several independent VM roots without replacing one.
        commands = commands.replace("basaltwater-ca.crt", f"basaltwater-ca-{fingerprint}.crt")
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
                    if key in {"debian", "arch", "fedora"}:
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
    return f'''<div data-trust-installer{fallback_attribute}>
<div class="trust-picker" data-trust-controls hidden>
<label>Operating system<select data-trust-platform>
{''.join(f'<option value="{key}">{label}</option>' for key, label, _ in platforms)}
</select></label>
<label>Shell<select data-trust-shell><option value="posix">Bash / zsh</option><option value="fish">fish (CachyOS default)</option></select>
<small>fish examples run the installer in Bash.</small></label>
<label>Browser<select data-trust-browser><option value="system">System trust / other app</option>
<option value="chromium">Chrome / Chromium</option><option value="firefox">Firefox</option></select>
<small>Linux browsers may use a separate certificate store.</small></label>
<label>Certificate source<select data-trust-method>
<option value="http">First enrollment · HTTP + SHA-256</option>
<option value="https">Already trusted · HTTPS</option><option value="file">Local certificate file</option>
</select></label></div>
<div data-trust-selected hidden><div class="trust-script-head"><h3 data-trust-title></h3>
<button type="button" data-trust-copy>Copy script</button></div>
<p class="trust-intro" data-trust-method-note></p>
<textarea class="trust-script-output" aria-label="Certificate installation script" data-trust-output readonly spellcheck="false"></textarea>
<p class="trust-copy-status" role="status" data-trust-status></p></div>
<div data-trust-fallback>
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
