"""Directory synchronization with rsync and systemd timers."""

from __future__ import annotations

import os
from typing import Any

from lib.config import SetupConfig
from lib.remote_utils import run, is_package_installed
from lib.task_utils import validate_frequency, validate_sync_paths


def install_rsync(config: SetupConfig) -> None:
    if is_package_installed("rsync"):
        print("  ✓ rsync already installed")
        return
    
    os.environ["DEBIAN_FRONTEND"] = "noninteractive"
    run(["apt-get", "install", "-y", "-qq", "rsync"])
    print("  ✓ rsync installed")

def parse_sync_spec(sync_spec: list[str]) -> dict[str, Any]:
    if len(sync_spec) != 3:
        raise ValueError(f"Invalid sync spec: expected 3 arguments, got {len(sync_spec)}")
    
    source, destination, interval = sync_spec
    
    if not source.startswith('/'):
        raise ValueError(f"Source path must be absolute: {source}")
    if not destination.startswith('/'):
        raise ValueError(f"Destination path must be absolute: {destination}")
    
    validate_frequency(interval, "interval")
    validate_sync_paths(source, destination, resolve=False)
    
    return {
        'source': source,
        'destination': destination,
        'interval': interval
    }
