"""Home directories and containment checks for the account running a command.

Call these as ``user_paths.effective_home()`` so that a test can redirect every
caller with one patch. ``lib.remote_utils.get_user_home()`` resolves another
account's home during setup.
"""

from __future__ import annotations

import os
import pwd


def effective_home() -> str:
    """Return the account's recorded home, ignoring a changed ``HOME``."""
    try:
        return pwd.getpwuid(os.geteuid()).pw_dir
    except KeyError as exc:
        raise RuntimeError("Could not resolve the current agent user's home") from exc


def expand_home_path(path: str, home: str) -> str:
    """Expand a leading ``~`` to the given home; other users' homes stay literal."""
    if path == "~":
        return home
    if path.startswith(f"~{os.path.sep}"):
        return os.path.join(home, path[2:])
    return path


def path_within(path: str, parent: str) -> bool:
    """Return whether a path is the parent or below it once symlinks are resolved."""
    try:
        resolved_parent = os.path.realpath(parent)
        return os.path.commonpath((os.path.realpath(path), resolved_parent)) == resolved_parent
    except ValueError:
        return False
