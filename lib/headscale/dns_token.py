"""The Cloudflare DNS token this controller saves and sends to control servers."""

from __future__ import annotations

from collections.abc import Mapping
import getpass
import json
import os
import shlex
import sys
from typing import TYPE_CHECKING
from urllib.parse import quote, urlencode
import warnings
import webbrowser

from lib.credentials import CredentialKey, load_workspace_credentials, set_workspace_credential
from lib.headscale.config import _domain
from lib.headscale.public_dns import (
    PublicDNSError, TokenRefused, check_access, count_zones, locate_zone, public_names, validate_token,
)

if TYPE_CHECKING:
    from lib.config import SetupConfig

SERVICE, NAME = "cloudflare", "dns"
TOKENS_URL = "https://dash.cloudflare.com/profile/api-tokens"
ATTEMPTS = 3


def token_page(domain: str) -> str:
    """Cloudflare's own form with the permission filled in; the zone is chosen there."""
    return TOKENS_URL + "?" + urlencode({
        "permissionGroupKeys": json.dumps([{"key": "dns", "type": "edit"}], separators=(",", ":")),
        "accountId": "*", "zoneId": "all", "name": f"Basaltwater DNS {domain}",
    }, quote_via=quote)


def save_command(domain: str) -> str:
    return "basaltw credentials cloudflare " + shlex.quote(domain)


def _parent(config: SetupConfig) -> str:
    """The likely zone, for messages. Cloudflare decides the real one."""
    labels = str(config.headscale_domain).split(".")
    return ".".join(labels[1:] if len(labels) > 2 else labels)


def _read_file(path: str) -> str:
    from lib.setup_common import _credential_source_path

    source = _credential_source_path(path, "Headscale DNS token file")
    if os.stat(source).st_mode & 0o077:
        raise ValueError(f"Headscale DNS token file must be private to its owner: chmod 600 {path}")
    if os.path.getsize(source) > 1024:
        raise ValueError("The DNS token file must contain only one Cloudflare API token")
    with open(source, encoding="utf-8") as file_obj:
        return validate_token(file_obj.read().strip())


def find_token(config: SetupConfig, saved: Mapping[CredentialKey, str]) -> str | None:
    """Return the explicit file's token, or the one saved for the closest parent zone."""
    if config.headscale_dns_token_file is not None:
        return _read_file(config.headscale_dns_token_file)
    labels = str(config.headscale_domain).split(".")
    for start in range(len(labels) - 1):
        token = saved.get((SERVICE, ".".join(labels[start:]), NAME))
        if token is not None:
            return validate_token(token)
    return None


def check_token(config: SetupConfig) -> None:
    """Report an unusable token or a conflicting record before any change."""
    if config.headscale_dns_token is None:
        return  # The control server keeps the copy it already has.
    try:
        check_access(config.headscale_dns_token, public_names(config))
    except TokenRefused as exc:
        hint = "" if config.headscale_dns_token_file else f". If the saved token expired or was revoked, replace it: {save_command(_parent(config))}"
        raise ValueError(f"{exc}{hint}") from None
    except PublicDNSError as exc:
        raise ValueError(str(exc)) from None


def obtain_token(config: SetupConfig, *, workspace: str | None = None) -> None:
    """Ask for a token unless one is saved, so nothing is built that cannot finish."""
    if find_token(config, load_workspace_credentials(workspace)) is not None:
        return
    domain = _parent(config)
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise ValueError(f"Managed public DNS needs a Cloudflare token. Save one first: {save_command(domain)}")
    save_token(domain, workspace=workspace)


def _open_page(domain: str) -> None:
    page = token_page(domain)
    print(f"Create a Cloudflare token for {domain} in your browser. Cloudflare asks you to sign in.")
    print(f"  1. Under Zone Resources, change All zones to Specific zone and choose {domain}.")
    print("  2. Continue to the summary, create the token and copy it.")
    print(f"\n{page}\n", flush=True)
    # Without a desktop, webbrowser would start a text browser in this terminal.
    if sys.platform == "darwin" or any(os.environ.get(name) for name in ("DISPLAY", "WAYLAND_DISPLAY", "BROWSER")):
        try:
            webbrowser.open(page)
        except webbrowser.Error:
            pass  # The printed address works in any browser.


def _read_token(interactive: bool) -> str:
    if not interactive:
        return sys.stdin.readline(1025).strip()
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass("Cloudflare token (hidden): ").strip()
        except getpass.GetPassWarning:
            raise EOFError from None


def save_token(domain: str, *, workspace: str | None = None) -> str:
    """Guide the browser step, prove the token works, then save it for its zone."""
    domain = _domain(domain)
    interactive = sys.stdin.isatty()
    if interactive:
        _open_page(domain)
    for remaining in reversed(range(ATTEMPTS if interactive else 1)):
        try:
            token = validate_token(_read_token(interactive))
            zone = locate_zone(token, domain)[1]
            break
        except (EOFError, KeyboardInterrupt):
            raise ValueError("No Cloudflare token was saved") from None
        except (ValueError, PublicDNSError) as exc:
            if not remaining:
                raise ValueError(f"{exc}. No Cloudflare token was saved") from None
            print(f"  {exc}. Paste it again, or press Ctrl+C to stop.")
    replaced = (SERVICE, zone, NAME) in load_workspace_credentials(workspace)
    set_workspace_credential(NAME, token, workspace, service=SERVICE, destination=zone)
    print(f"  ✓ Cloudflare token for {zone} saved on this controller")
    try:
        others = count_zones(token) - 1
    except PublicDNSError:
        others = 0
    if others > 0:
        print(f"  ⚠ This token can also change {others} other zone{'s' if others > 1 else ''}. Limit it to {zone} at {TOKENS_URL}")
    if replaced:
        print("  Rerun setup or a patch for the control server to send it the new token")
    return zone
