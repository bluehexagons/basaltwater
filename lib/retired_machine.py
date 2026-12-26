"""Clean up controller state that outlives a machine whose address may be reused."""

from __future__ import annotations

import os

from lib.ssh_enrollment import forget_host_pins, is_host_key_enrolled
from lib.ssh_utils import get_workspace_known_hosts_path


def _pin_paths() -> list[str]:
    return [get_workspace_known_hosts_path(), os.path.expanduser("~/.ssh/known_hosts")]


def describe_leftovers(host: str) -> list[str]:
    """Name what removing only the saved setup would leave behind."""
    from lib.headscale.management import has_enrolled_device

    leftovers = []
    if any(is_host_key_enrolled(host, known_hosts_path=path) for path in _pin_paths()):
        leftovers.append("saved SSH host keys")
    if has_enrolled_device(host):
        leftovers.append("private network device")
    return leftovers


def retire_machine(host: str) -> None:
    """Remove a machine's private network device, then its saved SSH host keys."""
    from lib.headscale.management import retire_machine as retire_device

    retire_device(host)
    for path in forget_host_pins(host, _pin_paths()):
        print(f"  ✓ Removed SSH host keys for {host} from {path}")
