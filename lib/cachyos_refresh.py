"""Replay a successful local setup using freshly upgraded Basaltwater code."""

from __future__ import annotations

import argparse
from dataclasses import replace
from functools import lru_cache
import json
import os
from pathlib import Path
import pwd
import re
import shlex
import stat
import sys
from datetime import datetime, timezone
from urllib.parse import urlsplit

from lib.arg_parser import add_setup_arguments
from lib.atomic_io import parse_json, read_json_file, write_json_atomic
from lib.cachyos import _OPTIONS, cachyos_config_from_args, is_cachyos, preflight_cachyos, validate_cachyos_config
from lib.channel_manager import ChannelError, get_channel_info, managed_repository_path, upgrade_channel
from lib.command_display import redacted_setup_parts
from lib.config import AGENT_TOOLS, SetupConfig
from lib.interactive_setup import prompt_for_webhook_targets
from lib.remote_utils import is_dry_run
from lib.validation import validate_filesystem_path, validate_positive_integer


_MAX_REPLAY_BYTES = 65536


class _SavedSetupParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValueError(f"Invalid saved CachyOS setup: {message}")


@lru_cache(maxsize=1)
def _saved_setup_parser() -> _SavedSetupParser:
    parser = _SavedSetupParser(add_help=False, allow_abbrev=False)
    add_setup_arguments(parser, allow_steps=True, include_system_type=True)
    return parser


class _RefreshOption(argparse.Action):
    """Retain explicit setup tokens, without introducing setup defaults."""

    def __call__(self, parser, namespace, values, option_string=None):
        overrides = dict(getattr(namespace, "setup_overrides", None) or {})
        tokens = list(overrides.get(self.dest, []))
        tokens.append(option_string)
        if isinstance(values, list):
            tokens.extend(values)
        elif values is not None:
            tokens.append(values)
        overrides[self.dest] = tokens
        namespace.setup_overrides = overrides


def add_refresh_arguments(parser: argparse.ArgumentParser, setup_parser: argparse.ArgumentParser) -> None:
    """Expose only supported local options, using setup's argument shapes."""
    for action in setup_parser._actions:
        if not action.option_strings or action.dest not in _OPTIONS - {"dry_run", "host", "username", "system_type"}:
            continue
        parser.add_argument(*action.option_strings, dest=action.dest, action=_RefreshOption,
                            nargs=action.nargs, default=argparse.SUPPRESS,
                            metavar=action.metavar, help="CachyOS refresh: " + (action.help or ""))


def _replay_arguments(config: SetupConfig, *, include_one_shot: bool = False) -> list[str]:
    selected = config.selected_agent_tools()
    replay = replace(config, agent_tools=selected,
                     notification_ca_file=config.notification_ca_file or None,
                     ssh_password_window=config.ssh_password_window if include_one_shot else None,
                     agent_tools_removed=[tool for tool in AGENT_TOOLS if tool not in selected])
    arguments = shlex.split(" ".join(replay.to_setup_command()))[1:]
    existing_options = set(zip(arguments, arguments[1:]))
    for tool in AGENT_TOOLS:
        option = "--agent-tool" if tool in selected else "--no-agent-tool"
        if (option, tool) not in existing_options:
            arguments.extend([option, tool])
    return arguments


def _panel_origin(spec: list[str]) -> tuple[str, int] | None:
    from lib.notifications import is_panel_link

    if spec[0] not in ("webhook", "web-panel") or not is_panel_link(spec[1].strip()):
        return None
    url = urlsplit(spec[1].strip())
    assert url.hostname
    return url.hostname, url.port or 443


def _preserve_panel_routes(saved: list[list[str]], updated: list[list[str]], *, dry_run: bool = False) -> None:
    """Carry restrictions to rotated links before setup can send an event."""
    from lib import notification_delivery as delivery
    from lib.notifications import NotificationConfig

    removed = {_panel_origin(spec) for spec in saved if spec not in updated}
    removed.discard(None)
    if not removed:
        return
    rules = delivery.routes()
    changes = {}
    for spec in updated:
        origin = _panel_origin(spec)
        if origin not in removed:
            continue
        prior = [item for item in saved if _panel_origin(item) == origin]
        default = {"enabled": True, "events": ["*"]}
        restrictions = [rules.get(delivery.key(NotificationConfig.from_string(":".join(item))), default)
                        for item in prior]
        if any(rule != restrictions[0] for rule in restrictions):
            raise ValueError("Panel destinations have different filters. Use basaltw notify replace individually")
        destination = delivery.key(NotificationConfig.from_string(":".join(spec)))
        if rules.get(destination, default) != restrictions[0]:
            changes[destination] = restrictions[0]
    if changes and not dry_run:
        delivery.save_routes({**rules, **changes})


def _merge_webhooks(saved: list[list[str]], additions: list[list[str]]) -> list[list[str]]:
    """Keep unrelated destinations, replacing credentials for a pinned panel."""
    from lib.notification_trust import LAN_FIRST_USE, split_panel_fragment
    from lib.notifications import validate_notification_args

    validate_notification_args(additions)

    result = list(saved)
    for spec in additions:
        origin = _panel_origin(spec)
        if origin:
            prior = [item for item in result if _panel_origin(item) == origin]
            _, pin = split_panel_fragment(spec[1].partition("#")[2])
            prior_pins = {split_panel_fragment(item[1].partition("#")[2])[1] for item in prior}
            if pin == LAN_FIRST_USE and prior_pins - {None, LAN_FIRST_USE}:
                raise ValueError("Use the full link with the panel CA hash to retain verified trust")
            if pin is not None:
                result = [item for item in result if item not in prior]
            elif prior_pins - {None}:
                raise ValueError("Use the full link with the panel CA hash, or run setup to remove the pin")
        if spec not in result:
            result.append(spec)
    return result


def _merge_overrides(arguments: list[str], overrides: dict[str, list[str]]) -> tuple[list[str], SetupConfig]:
    _parse_saved_arguments(arguments)
    parser = _saved_setup_parser()
    saved = parser.parse_intermixed_args(arguments[1:])
    tokens = [token for values in overrides.values() for token in values]
    additions = parser.parse_args(["agent_cachyos", "localhost", _account().pw_name, *tokens])
    if set(additions.agent_tools or []) & set(additions.no_agent_tools or []):
        raise ValueError("Do not both select and exclude the same agent in refresh")
    if "t3code_desktop" in overrides and {"web_interface_host", "web_interface_port"} & overrides.keys():
        raise ValueError("Web bind/port options cannot be combined with --t3code-desktop")
    for name in overrides:
        if name not in _OPTIONS - {"dry_run", "host", "username", "system_type"}:
            raise ValueError(f"Unsupported refresh override: {name}")
        value = getattr(additions, name)
        if name == "notify_specs":
            prompt_for_webhook_targets(value)
            value = _merge_webhooks(saved.notify_specs or [], value)
        elif isinstance(value, list):
            combined = [*(getattr(saved, name) or []), *value]
            value = []
            for item in combined:
                if item not in value:
                    value.append(item)
        setattr(saved, name, value)
    # Saved provider exclusions are explicit. A new selection must override
    # its old opposite, without losing exclusions for the other providers.
    for name, opposite in (("agent_tools", "no_agent_tools"), ("no_agent_tools", "agent_tools")):
        if name in overrides:
            setattr(saved, opposite, [tool for tool in getattr(saved, opposite) or []
                                      if tool not in (getattr(additions, name) or [])])
    if "t3code_desktop" in overrides:
        saved.web_interfaces = None
        saved.web_interface_host = None
        saved.web_interface_port = parser.get_default("web_interface_port")
    elif "web_interfaces" in overrides:
        saved.t3code_desktop = False
    if getattr(additions, "clear_access_sources", False):
        saved.access_sources = additions.access_sources
    elif "access_sources" in overrides:
        saved.clear_access_sources = False
    if "install_ssh" in overrides and additions.install_ssh is False:
        saved.ssh_password_auth = False
        saved.ssh_password_window = None
        if additions.ssh_password_auth or additions.ssh_password_window is not None:
            raise ValueError("SSH password options require --ssh")
    elif "ssh_password_window" in overrides and "ssh_password_auth" not in overrides:
        saved.ssh_password_auth = False
    config = cachyos_config_from_args(saved)
    arguments = _replay_arguments(config, include_one_shot=True)
    return arguments, _parse_execution_arguments(arguments)


def _account() -> pwd.struct_passwd:
    if os.geteuid() == 0 or os.geteuid() != os.getuid():
        raise ValueError("Run refresh/setup as the desktop user, without sudo")
    return pwd.getpwuid(os.getuid())


def _record_path() -> Path:
    home = Path(_account().pw_dir)
    path = home / ".local/state/basaltwater/cachyos/last-setup.json"
    validate_filesystem_path(str(path))
    for parent in (path.parent, *path.parent.parents):
        if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
            raise ValueError(f"Unsafe saved setup directory: {parent}")
        if parent.is_relative_to(home) and parent.exists():
            info = parent.stat()
            if info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise ValueError(f"Saved setup directory must be owned by you and not writable by others: {parent}")
    if path.exists() or path.is_symlink():
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077):
            raise ValueError("Saved setup must be a private regular file owned by the desktop user")
    return path


def _parse_saved_arguments(arguments: object) -> SetupConfig:
    config = _parse_execution_arguments(arguments)
    if config.ssh_password_window is not None:
        raise ValueError("Saved CachyOS setup must not contain --ssh-password-window; rerun setup to replace it")
    return config


def _validate_argument_limits(arguments: object) -> None:
    if (not isinstance(arguments, list) or not 3 <= len(arguments) <= 512
            or any(not isinstance(value, str) or not value or len(value) > 4096
                   or any(ord(char) < 32 or ord(char) == 127 for char in value)
                   for value in arguments)
            or arguments[:2] != ["setup", "agent_cachyos"]):
        raise ValueError("Invalid saved CachyOS setup arguments")


def saved_setup_record(config: SetupConfig) -> dict[str, object]:
    """Check the actual on-disk representation against the reader's limits."""
    arguments = _replay_arguments(config)
    _validate_argument_limits(arguments)
    record = {"schema_version": 1, "arguments": arguments}
    # Match write_json_atomic's indentation, escaping and trailing newline.
    if len(json.dumps(record, indent=2).encode("utf-8")) + 1 > _MAX_REPLAY_BYTES:
        raise ValueError("CachyOS setup exceeds the 64 KiB saved selection limit. "
                         "Reduce the number or length of repository or webhook entries.")
    return record


def _parse_execution_arguments(arguments: object) -> SetupConfig:
    """Validate immediate execution without treating one-shot authorization as saved policy."""
    _validate_argument_limits(arguments)
    parser = _saved_setup_parser()
    # Older records placed --t3code-desktop before the optional username.
    config = cachyos_config_from_args(parser.parse_intermixed_args(arguments[1:]))
    if config.username != _account().pw_name or config.dry_run:
        raise ValueError("Saved setup must belong to this desktop user and must not be a dry run")
    return config


def save_successful_setup(config: SetupConfig) -> None:
    """Final plugin step: failed runs and previews never replace the selection."""
    if config.dry_run or is_dry_run():
        return
    validate_cachyos_config(config)
    # Make provider exclusions explicit so a profile-default change cannot
    # silently opt the user into another currently supported coding agent.
    record = saved_setup_record(config)
    arguments = record["arguments"]
    _parse_saved_arguments(arguments)
    path = _record_path()
    home = Path(_account().pw_dir)
    for parent in reversed(path.parent.parents):
        if parent == home or parent.is_relative_to(home):
            parent.mkdir(mode=0o700, exist_ok=True)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    _record_path()
    write_json_atomic(str(path), record, mode=0o600)
    # Keep the replay contract compatible with older launchers. The private
    # receipt is informational and never used as executable setup arguments.
    from lib.cachyos_doctor import collect_cachyos_doctor, _probe
    from lib.cachyos_health import source_metadata

    try:
        report = collect_cachyos_doctor(config=config)
        for observation in report["capabilities"]:
            if observation["name"] == "notifications.webhook":
                observation["state"] = "deferred"
                observation["reason"] = "This setup's webhook result is pending; consult last-notification.json after delivery."
        receipt = {
            "schema_version": 1,
            "completed_at": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
            "source": source_metadata(_probe, os.getuid()),
            "arguments": arguments,
            "observations": report["capabilities"],
        }
        receipt_path = path.with_name("last-report.json")
        if receipt_path.is_symlink() or (receipt_path.exists() and not receipt_path.is_file()):
            raise ValueError("Unsafe setup receipt")
        write_json_atomic(str(receipt_path), receipt, mode=0o600)
    except (OSError, ValueError, KeyError):
        print("  WARNING: Setup saved, but its diagnostic receipt could not be recorded")
    print("  Saved successful local setup; use `basaltw refresh` to upgrade and repeat it")


def load_saved_setup() -> tuple[list[str], SetupConfig]:
    path = _record_path()
    if not path.exists():
        raise ValueError("No successful CachyOS setup has been saved. Run your usual "
                         "`basaltw setup agent_cachyos localhost ...` command once first; "
                         "older runs cannot be reconstructed automatically.")
    record = read_json_file(str(path), max_bytes=_MAX_REPLAY_BYTES)
    if (not isinstance(record, dict) or set(record) != {"schema_version", "arguments"}
            or type(record["schema_version"]) is not int or record["schema_version"] != 1):
        raise ValueError("Unsupported saved CachyOS setup format; rerun setup with your desired flags")
    arguments = record["arguments"]
    config = _parse_saved_arguments(arguments)
    return arguments, config


def inspect_successful_setup_source() -> dict[str, str | None] | None:
    """Read only allowlisted source evidence; never return saved arguments."""
    try:
        path = _record_path().with_name("last-report.json")
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077):
            return None
        value = read_json_file(str(path), max_bytes=256 * 1024)
        if (not isinstance(value, dict) or type(value.get("schema_version")) is not int
                or value["schema_version"] != 1 or not isinstance(value.get("source"), dict)):
            return None
        commit = value["source"].get("commit")
        completed = value.get("completed_at")
        if (commit is not None and (not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40,64}", commit))
                or not isinstance(completed, str) or len(completed) > 40
                or any(ord(char) < 32 or ord(char) == 127 for char in completed)
                or datetime.fromisoformat(completed).tzinfo is None):
            return None
        return {"commit": commit, "completed_at": completed}
    except (OSError, ValueError, KeyError, UnicodeError):
        return None


def _exec_private_setup(entry: str, arguments: list[str]) -> None:
    """Keep webhook URLs out of the new process's command line and environment."""
    payload = json.dumps(arguments).encode("utf-8")
    if len(payload) > _MAX_REPLAY_BYTES:
        raise ValueError("CachyOS refresh arguments exceed the saved setup limit")
    with os.fdopen(os.memfd_create("basaltwater-refresh"), "w+b") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(payload)
        stream.seek(0)
        os.set_inheritable(stream.fileno(), True)
        os.execv(sys.executable, [sys.executable, entry, "--cachyos-refresh-fd", str(stream.fileno())])


def read_refresh_arguments(value: str) -> list[str]:
    """Consume the anonymous handoff before running any setup steps."""
    descriptor = validate_positive_integer(value, "refresh descriptor")
    if descriptor < 3:
        raise ValueError("Invalid refresh descriptor")
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size > _MAX_REPLAY_BYTES):
            raise ValueError("Unsafe refresh descriptor")
        payload = stream.read(_MAX_REPLAY_BYTES + 1)
    if len(payload) != info.st_size:
        raise ValueError("Incomplete refresh handoff")
    arguments = parse_json(payload)
    _parse_execution_arguments(arguments)
    return arguments


def run_refresh_command(args: argparse.Namespace) -> int:
    """Upgrade once, then exec the new CLI rather than using already loaded code."""
    try:
        if not is_cachyos():
            raise ValueError("refresh currently supports only a saved local agent_cachyos setup")
        original, config = load_saved_setup()
        saved_specs = config.notify_specs or []
        arguments = _replay_arguments(config)
        overrides = getattr(args, "setup_overrides", None)
        if overrides:
            arguments, config = _merge_overrides(arguments, overrides)
        repository = managed_repository_path()
        if args.dry_run:
            _preserve_panel_routes(saved_specs, config.notify_specs or [], dry_run=True)
            info = get_channel_info(repository)
            if not info.get("channel") or info.get("installation_type") == "setup-snapshot":
                raise ValueError("refresh requires an installation with a managed upgrade channel")
            print(f"[DRY-RUN] Would upgrade Basaltwater on channel {info['channel']}; no fetch or checkout")
            print("Saved setup: " + " ".join(redacted_setup_parts(config.to_setup_command())))
            from remote_setup import run_cachyos_setup

            return run_cachyos_setup(replace(config, dry_run=True))
        from common.cachyos_t3 import COMPLETION_LOCK_FD_ENV, setup_completion_lock

        # Exclude earlier completion workers across source replacement as well
        # as setup. Carry the held inode into the freshly exec'd CLI so there
        # is no unlocked gap in which a worker can close this T3 terminal.
        with setup_completion_lock(config) as descriptor:
            if load_saved_setup()[0] != original:
                raise ValueError("Saved setup changed during refresh. Retry with the latest selection")
            preflight_cachyos(config)
            _preserve_panel_routes(saved_specs, config.notify_specs or [])
            info = upgrade_channel(repository)
            print(f"Basaltwater is at {str(info['commit'])[:12]} on {info['channel']}")
            print("Repeating the saved setup with the updated code:", flush=True)
            print(" ".join(redacted_setup_parts(config.to_setup_command())), flush=True)
            # Never resolve basaltw through PATH: it could select a different copy.
            entry = str(Path(repository) / "basaltwater.py")
            previous = os.environ.get(COMPLETION_LOCK_FD_ENV)
            try:
                os.set_inheritable(descriptor, True)
                os.environ[COMPLETION_LOCK_FD_ENV] = str(descriptor)
                if config.notify_specs:
                    _exec_private_setup(entry, arguments)
                else:
                    os.execv(sys.executable, [sys.executable, entry, *arguments])
            finally:
                # Successful exec never returns. Restore on dispatch failure
                # (and in mocked tests), then let the context release the lock.
                os.set_inheritable(descriptor, False)
                if previous is None:
                    os.environ.pop(COMPLETION_LOCK_FD_ENV, None)
                else:
                    os.environ[COMPLETION_LOCK_FD_ENV] = previous
        return 0
    except (ChannelError, OSError, ValueError, RuntimeError) as exc:
        print(f"Error: {exc}")
        return 1
