"""Data integrity checking with par2 and systemd timers."""

from __future__ import annotations

import os
from typing import Any

from lib.config import SetupConfig
from lib.remote_utils import run, is_package_installed
from lib.task_utils import validate_frequency


def install_par2(config: SetupConfig) -> None:
    if is_package_installed("par2"):
        print("  ✓ par2 already installed")
        return
    
    os.environ["DEBIAN_FRONTEND"] = "noninteractive"
    run(["apt-get", "install", "-y", "-qq", "par2"])
    print("  ✓ par2 installed")

def parse_scrub_spec(scrub_spec: list[str]) -> dict[str, Any]:
    if len(scrub_spec) != 4:
        raise ValueError(f"Invalid scrub spec: expected 4 arguments, got {len(scrub_spec)}")
    
    directory, database_path, redundancy, frequency = scrub_spec
    
    if not directory.startswith('/'):
        raise ValueError(f"Directory path must be absolute: {directory}")
    
    if not database_path.startswith('/'):
        database_path = os.path.join(directory, database_path)
    
    database_path = os.path.normpath(database_path)
    
    if not redundancy.endswith('%'):
        raise ValueError(f"Redundancy must end with '%': {redundancy}")
    try:
        redundancy_value = int(redundancy[:-1])
        if redundancy_value < 1 or redundancy_value > 100:
            raise ValueError(f"Redundancy percentage must be between 1 and 100: {redundancy}")
    except ValueError as e:
        if "invalid literal" in str(e):
            raise ValueError(f"Invalid redundancy format: {redundancy}")
        raise
    
    validate_frequency(frequency)
    
    return {
        'directory': directory,
        'database_path': database_path,
        'redundancy': redundancy,
        'frequency': frequency
    }
