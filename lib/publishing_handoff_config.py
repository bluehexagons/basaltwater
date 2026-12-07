"""Configuration for a storage host's publishing inbox."""

from __future__ import annotations

import os
from pathlib import Path
import re

from lib.types import NestedStrList, StrList
from lib.validation import validate_filesystem_path


STATE_DIR = ".basaltwater-publishing"


def inbox_paths(incoming: str, releases: str) -> tuple[Path, Path]:
    paths = []
    for value in (incoming, releases):
        validate_filesystem_path(value)
        if not re.fullmatch(r"/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+", value) or os.path.normpath(value) != value:
            raise ValueError("Publishing inbox paths must be normalized, absolute paths without spaces")
        paths.append(Path(value))
    source, destination = paths
    if source == destination or source.parent != destination.parent or source.parent == Path("/"):
        raise ValueError("Publishing inbox and releases must be separate sibling directories on the same storage")
    if any(path.name.startswith(".") for path in paths):
        raise ValueError("Choose non-hidden names for publishing inbox and releases directories")
    return source, destination


def validate_publishing_inbox(declaration: StrList | None, *, samba: bool,
                              shares: NestedStrList | None, system_type: str) -> None:
    if declaration is None:
        return
    if not isinstance(declaration, list) or len(declaration) != 3 or not all(isinstance(value, str) for value in declaration):
        raise ValueError("--publishing-inbox requires INCOMING RELEASES READ_GROUP")
    incoming, releases = inbox_paths(*declaration[:2])
    if not any(incoming.is_relative_to(root) for root in ("/srv", "/data", "/mnt")):
        raise ValueError("Place the publishing inbox below /srv, /data or /mnt")
    if system_type in {"server_proxmox", "server_wsl", "agent_cachyos", "server_github_runner", "custom_steps"}:
        raise ValueError("--publishing-inbox requires a managed Debian server or workstation")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,127}", declaration[2]):
        raise ValueError("Use a local group name for publishing inbox read access")
    writable = False
    for share in shares or ():
        if len(share) < 4:
            continue  # Validated by Samba setup.
        path = Path(os.path.normpath(share[2].strip()))
        if share[0] == "write":
            writable |= path == incoming
        if any(root.is_relative_to(path) or path.is_relative_to(root)
               for root in (incoming.parent / STATE_DIR, releases)):
            if not (path == releases and share[0] == "read" and declaration[2] == f"smb_{share[1]}_read"):
                raise ValueError("Publishing releases must stay private or use their matching read-only Samba share")
    if not samba or not writable:
        raise ValueError("--publishing-inbox requires --samba and a matching writable --share for INCOMING")
