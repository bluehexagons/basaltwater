#!/usr/bin/env python3
"""Check an installed HTTPS panel on a test VM using isolated browser profiles."""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from common.browser_automation_steps import verify_playwright_release
from common.service_tools.web_panel_refresh import SCRIPT_URL
from lib.agent.browser import _environment, _runtime, browser_node
from lib.validation import validate_filesystem_path, validate_network_port, validate_no_control_characters
from lib.validators import validate_ip_address, validate_username


def read_password(path: Path) -> str:
    validate_filesystem_path(str(path), must_exist=True)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Use a private password file owned by the current user")
        raw = stream.read(4097)
    if len(raw) > 4096:
        raise ValueError("Password file is too large")
    password = raw.decode("utf-8").removesuffix("\n").removesuffix("\r")
    validate_no_control_characters(password, "Web panel password")
    if not password:
        raise ValueError("Empty password file")
    return password


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("address", help="IPv4 address on the panel certificate")
    parser.add_argument("username")
    parser.add_argument("--port", type=int, default=443)
    parser.add_argument("--ca", type=Path, required=True, help="Panel CA obtained independently over trusted SSH")
    parser.add_argument("--password-file", type=Path, required=True)
    parser.add_argument("--publishing", action="store_true", help="Require GitHub CLI and publishing features")
    args = parser.parse_args(argv)
    if os.environ.get("CI"):
        parser.error("Installed panel checks run on development machines, outside CI")
    try:
        if not validate_ip_address(args.address) or not validate_username(args.username):
            raise ValueError("Expected a VM IPv4 address and setup username")
        address = ipaddress.IPv4Address(args.address)
        port = validate_network_port(args.port)
        validate_filesystem_path(str(args.ca), must_exist=True)
        if not args.ca.is_file():
            raise ValueError("Expected a CA file")
        password = read_password(args.password_file)
        runtime = _runtime("managed", None)
        if not runtime:
            raise ValueError("The managed Playwright installation is required")
        verify_playwright_release(Path(runtime["root"]), stable=True)
        config = {"url": f"https://{address}:{port}", "ca": str(args.ca.resolve()), "username": args.username,
                  "password": password, "publishing": args.publishing,
                  "module": runtime["module"], "script": SCRIPT_URL}
        node = browser_node("managed", None)
        with tempfile.TemporaryDirectory(prefix="panel-vm-check-") as scratch:
            env = _environment("managed")
            env.update(TMPDIR=scratch, HOME=scratch)
            result = subprocess.run([node, str(ROOT / "tests/browser/installed.cjs")], env=env, cwd=ROOT,
                                    input=json.dumps(config), text=True, timeout=180, check=False)
            return result.returncode
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
