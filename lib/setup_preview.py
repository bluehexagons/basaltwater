"""Compare replayable setup options with the controller's own run history."""

from __future__ import annotations

from difflib import ndiff

from lib.cache import last_successful_setup
from lib.config import SetupConfig


# Compare every rendered option, but show values only for familiar policy and
# sizing flags. URLs, paths, identities and credentials stay out of the diff.
_SHOW_VALUES = frozenset({
    "-t", "--machine", "--memory", "--cores", "--balloon-min", "--swap-mode",
    "--agent-tool", "--no-agent-tool", "--git-access", "--agent-auth", "--git-auth",
    "--browser", "--browser-automation", "--web-interface", "--web-interface-port",
    "--web-port", "--web-panel", "--approval-panel", "--access-source",
    "--ssh-access-source", "--rdp-source", "--web-interface-source",
})


def _options(parts: list[str]) -> dict[str, list[str]]:
    options: dict[str, list[str]] = {}
    # setup_arguments emits one shell-quoted fragment per option after the
    # command, address and username. Keep repeated flags in their original order.
    for fragment in parts[3:]:
        flag = fragment.partition(" ")[0].partition("=")[0]
        options.setdefault(flag, []).append(fragment)
    return options


def setup_changes(previous: SetupConfig, requested: SetupConfig) -> list[str]:
    """Compare commands after applying the same persistence rules to both."""
    def replay(config: SetupConfig) -> list[str]:
        return SetupConfig.from_dict(config.host, config.system_type, config.to_dict()).to_setup_command()

    before, after = replay(previous), replay(requested)
    changes: list[str] = []
    if previous.system_type != requested.system_type:
        changes.append(f"Profile changed from {previous.system_type} to {requested.system_type}")
    if before[1] != after[1]:
        changes.append("Target address or prefix changed")
    if previous.username != requested.username:
        changes.append("Setup account changed")
    old, new = _options(before), _options(after)
    for flag in sorted(old.keys() | new.keys()):
        if old.get(flag) == new.get(flag):
            continue
        left, right = old.get(flag, []), new.get(flag, [])
        if flag in _SHOW_VALUES and all(part.isprintable() for part in left + right):
            changes.extend(line for line in ndiff(left, right) if line.startswith(("- ", "+ ")))
        elif flag not in old:
            changes.append(f"+ {flag}")
        elif flag not in new:
            changes.append(f"- {flag}")
        else:
            changes.append(f"~ {flag} (values changed)")
    return changes


def print_setup_changes(config: SetupConfig) -> None:
    """Historical comparisons are informational and never gate a preview."""
    try:
        run = last_successful_setup(config.host)
        if run is None:
            print("No successful setup or patch recorded for this host in this workspace.")
            return
        changes = setup_changes(run.config, config)
    except (ValueError, TypeError, AttributeError, KeyError, OSError):
        print("Cannot compare setup commands. Check this host's controller history.")
        return
    print(f"Controller command changes since the {run.description} (no live comparison)")
    if changes:
        for line in changes:
            print(f"  {line}")
        if any(line.startswith("- ") for line in changes):
            print("  Removing an option may leave previously installed software in place.")
    else:
        print("  No changes to replayable options.")
