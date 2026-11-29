"""Allocate a private directory for output retained by standalone skill scripts."""

from __future__ import annotations

import os
from pathlib import Path
import stat
import sys
import tempfile


def new_artifact_directory(prefix: str) -> Path:
    if not sys.platform.startswith("linux"):
        return Path(tempfile.mkdtemp(prefix=prefix))
    root = Path.home()
    for name in (".local", "state", "basaltwater", "development-artifacts"):
        root /= name
        root.mkdir(mode=0o700, exist_ok=True)
        info = root.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & (0o077 if name == "development-artifacts" else 0o022)):
            raise ValueError(f"Unsafe retained artifact directory: {root}")
    return Path(tempfile.mkdtemp(prefix=prefix, dir=root))
