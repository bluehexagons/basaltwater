"""Read reusable, non-executable options on the setup controller."""

from __future__ import annotations

import argparse
import shlex

from lib.atomic_io import read_regular_file
from lib.software_options import SOFTWARE_OPTIONS
from lib.validation import validate_no_control_characters


# Explicitly shared settings only. Keep target selection, workspace, secret
# inputs, lifecycle actions and execution controls on the command line.
_SHARED_OPTIONS = frozenset({
    "--timezone", "--tags", "--memory", "--cores", "--swap-mode",
    "--gh", "--no-gh", "--codex", "--claude", "--opencode", "--antigravity",
    "--agent-tool", "--no-agent-tool", "--agent-auth", "--agent-workspace",
    "--git-access", "--git-lfs", "--no-git-lfs", "--git-name", "--git-email", "--repo",
    "--t3code-ready", "--t3code-desktop", "--browser", "--browser-automation",
    "--no-browser-automation", "--web-interface", "--web-interface-port",
    "--web-interface-lan", "--no-web-interface-lan", "--web-interface-source",
    "--access-source", "--ssh-access-source", "--rdp-source", "--web-port",
    *(option.flag for option in SOFTWARE_OPTIONS),
    *("--no-" + option.flag[2:] for option in SOFTWARE_OPTIONS if option.opt_out),
})


def _read_options(path: str, actions: dict[str, argparse.Action]) -> list[str]:
    raw = read_regular_file(path, max_bytes=65536, label="Setup options file")
    try:
        lines = raw.decode("utf-8").splitlines()
    except UnicodeDecodeError as exc:
        raise ValueError(f"{path} must be a UTF-8 options file") from exc
    options = []
    for number, line in enumerate(lines, start=1):
        location = f"{path}:{number}"
        try:
            words = shlex.split(line, comments=True)
        except ValueError as exc:
            raise ValueError(f"{location} has invalid quoting") from exc
        if not words:
            continue
        flag, equals, value = words[0].partition("=")
        if flag not in _SHARED_OPTIONS or flag not in actions:
            raise ValueError(f"{location} requires a supported shared setup option")
        values = [value, *words[1:]] if equals else words[1:]
        if actions[flag].nargs == 0:
            if values:
                raise ValueError(f"{location} takes only the {flag} switch")
            options.append(flag)
        else:
            if len(values) != 1 or not values[0]:
                raise ValueError(f"{location} requires exactly one value for {flag}")
            validate_no_control_characters(values[0], location)
            # Keep values attached, including for --access-source (nargs='+').
            # A file cannot supply positionals or consume a following argument.
            options.append(f"{flag}={values[0]}")
    if not options:
        raise ValueError(f"{path} contains no shared setup options")
    return options


def expand_options_files(words: list[str], actions: dict[str, argparse.Action]) -> list[str]:
    result = []
    tokens = iter(words)
    for word in tokens:
        if word == "--":
            result.extend([word, *tokens])
            break
        if word == "--options-file":
            path = next(tokens, "")
            if not path or path.startswith("-"):
                raise ValueError("--options-file requires a path")
        elif word.startswith("--options-file="):
            path = word.partition("=")[2]
        else:
            result.append(word)
            continue
        result.extend(_read_options(path, actions))
    return result
