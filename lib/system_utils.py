#!/usr/bin/env python3

from __future__ import annotations

import getpass
import os
import subprocess


def get_current_username() -> str:
    return getpass.getuser()


def get_local_timezone() -> str:
    if os.path.exists("/etc/timezone"):
        try:
            with open("/etc/timezone", "r") as f:
                tz = f.read().strip()
                if tz:
                    return tz
        except OSError:
            pass  # Fall through to next method if file read fails

    if os.path.islink("/etc/localtime"):
        try:
            target = os.readlink("/etc/localtime")
            if "zoneinfo/" in target:
                tz = target.split("zoneinfo/", 1)[1]
                if tz:
                    return tz
        except OSError:
            pass  # Fall through to timedatectl if symlink read fails

    try:
        result = subprocess.run(
            ["timedatectl", "show", "-p", "Timezone", "--value"],
            capture_output=True, text=True, timeout=5
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass  # Fall through to UTC default if timedatectl unavailable or fails

    return "UTC"
