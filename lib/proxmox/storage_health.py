"""Read-only storage observations shared by host and backup checks."""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from collections.abc import Callable
from pathlib import PurePosixPath

from lib.proxmox.hosts import ProxmoxHost
from lib.validation import validate_filesystem_path


CommandRunner = Callable[[ProxmoxHost, str], subprocess.CompletedProcess[str]]

SMARTD_JOURNAL_LIMIT = 100
_SMARTD_JOURNAL_COMMAND = (
    "timeout 5s journalctl --no-pager --quiet --unit=smartmontools.service "
    "--identifier=smartd --since='24 hours ago' "
    f"--lines={SMARTD_JOURNAL_LIMIT} --output=json --output-fields=PRIORITY,MESSAGE"
)
_SMARTD_MEDIA_WARNING = re.compile(
    r"Device: (/dev/[A-Za-z0-9_.+/-]{1,128})(?: \[[A-Za-z0-9_+/,-]{1,64}\])?, "
    r"([1-9][0-9]{0,19}) (Currently unreadable \(pending\)|Offline uncorrectable) sectors?"
)


def read_smartd_sample(
    host: ProxmoxHost,
    run_command: CommandRunner,
) -> tuple[int, dict[tuple[str, str], int]] | None:
    """Return the journal warning count and peak media counts without disk I/O."""
    try:
        result = run_command(host, _SMARTD_JOURNAL_COMMAND)
        if result.returncode != 0:
            return None
        entries = result.stdout.strip().splitlines()
        if not entries or len(entries) > SMARTD_JOURNAL_LIMIT:
            return None
        warning_count = 0
        media_counts: dict[tuple[str, str], int] = {}
        for line in entries:
            record = json.loads(line)
            priority = record.get("PRIORITY") if isinstance(record, dict) else None
            if priority not in ("0", "1", "2", "3", "4", "5", "6", "7"):
                return None
            if int(priority) <= 4:
                warning_count += 1
                message = record.get("MESSAGE")
                match = _SMARTD_MEDIA_WARNING.fullmatch(message) if isinstance(message, str) else None
                if match:
                    device, count, kind = match.groups()
                    key = (device, kind.lower())
                    media_counts[key] = max(media_counts.get(key, 0), int(count))
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    return warning_count, media_counts


def _backup_directory(config: dict) -> PurePosixPath:
    """Resolve Proxmox's default or overridden backup subdirectory."""
    root = config.get("path")
    overrides = config.get("content-dirs", "")
    if not isinstance(root, str) or not isinstance(overrides, str):
        raise ValueError("Invalid directory storage configuration")
    folder = "dump"
    for item in re.split(r"[,;\s]+", overrides):
        if item.startswith("backup="):
            folder = item.removeprefix("backup=")
    validate_filesystem_path(root)
    validate_filesystem_path(folder)
    if (not PurePosixPath(root).is_absolute() or PurePosixPath(folder).is_absolute()
            or ".." in PurePosixPath(root, folder).parts):
        raise ValueError("Invalid directory storage path")
    return PurePosixPath(root, folder)


def inspect_backup_directory(
    host: ProxmoxHost, config: dict, media_devices: set[str], run_command: CommandRunner,
) -> tuple[bool, list[str]]:
    """Check mount write flags and correlate block ancestors with recent media alerts."""
    path = _backup_directory(config)
    # The first backup may still need to create the dump directory.
    cmd = (
        f"target={shlex.quote(str(path))}; "
        f'if [ ! -d "$target" ]; then target={shlex.quote(config["path"])}; fi; '
        'timeout 5s findmnt --json --output SOURCE,OPTIONS --target "$target"'
    )
    result = run_command(host, cmd)
    try:
        mounts = json.loads(result.stdout)["filesystems"]
        if result.returncode or not isinstance(mounts, list) or len(mounts) != 1:
            raise ValueError
        source = mounts[0]["source"]
        options = mounts[0]["options"]
        if not isinstance(source, str) or not source or not isinstance(options, str):
            raise ValueError
        flags = set(options.split(","))
        if not flags.intersection({"rw", "ro", "emergency_ro"}):
            raise ValueError
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("Could not verify backup directory mount options") from exc
    read_only = bool(flags.intersection({"ro", "emergency_ro"}))
    device = source.partition("[")[0]  # findmnt appends a subvolume or bind path
    if not media_devices or not device.startswith("/dev/"):
        return read_only, []
    validate_filesystem_path(device)
    if ".." in PurePosixPath(device).parts:
        raise ValueError("Invalid backup device path")
    parents = run_command(host, shlex.join([
        "timeout", "5s", "lsblk", "--inverse", "--noheadings", "--raw",
        "--paths", "--output", "NAME", "--", device,
    ]))
    if parents.returncode or not parents.stdout.strip():
        raise ValueError("Could not inspect backup device ancestry")
    return read_only, sorted(media_devices.intersection(parents.stdout.splitlines()))
