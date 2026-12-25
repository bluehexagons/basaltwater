"""Standalone parser and handler for saved Headscale references."""

from __future__ import annotations

import argparse

from lib.lazy_imports import lazy_names

__getattr__, _lazy = lazy_names(globals(), {
    "uuid": ("uuid", None),
    "HeadscaleServer": ("lib.headscale.registry", "HeadscaleServer"),
    "_validate_name": ("lib.headscale.registry", "_validate_name"),
    "_validate_url": ("lib.headscale.registry", "_validate_url"),
    "list_servers": ("lib.headscale.registry", "list_servers"),
    "mutate_servers": ("lib.headscale.registry", "mutate_servers"),
    "resolve_server": ("lib.headscale.registry", "resolve_server"),
    "get_workspace_dir": ("lib.workspace", "get_workspace_dir"),
})


def _complete_server_names(prefix: str, parsed_args: argparse.Namespace, **kwargs) -> list[str]:
    """Offer names from the active workspace without creating or changing state."""
    del kwargs
    try:
        workspace = getattr(parsed_args, "workspace", None) or _lazy("get_workspace_dir")()
        return [server.name for server in _lazy("list_servers")(workspace)
                if server.name.casefold().startswith(prefix.casefold())]
    except (OSError, ValueError):
        # Completion is advisory; the command itself reports corrupt state.
        return []


def add_headscale_parser(subparsers) -> argparse.ArgumentParser:
    """Register the ``headscale`` command and return its parser."""
    parser = subparsers.add_parser("headscale", help="Manage saved Headscale server references")
    commands = parser.add_subparsers(dest="headscale_action", required=True)

    def common(command):
        command.add_argument("--workspace")
        command.add_argument("--dry-run", action="store_true")

    add = commands.add_parser("add", help="Save a server reference")
    common(add)
    add.add_argument("name")
    add.add_argument("--url", required=True)
    add.add_argument("--origin", choices=("managed", "external"), default="external")
    add.add_argument("--onboarding-url")

    listing = commands.add_parser("list", help="List saved references")
    common(listing)

    show = commands.add_parser("show", help="Show one saved reference")
    common(show)
    show.add_argument("reference").completer = _complete_server_names

    rename = commands.add_parser("rename", help="Rename a saved reference")
    common(rename)
    rename.add_argument("reference").completer = _complete_server_names
    rename.add_argument("name")

    remove = commands.add_parser("remove", help="Remove a local reference")
    common(remove)
    remove.add_argument("reference").completer = _complete_server_names

    onboarding = commands.add_parser("onboarding", help="Print a trusted onboarding page URL")
    common(onboarding)
    onboarding.add_argument("reference").completer = _complete_server_names
    return parser


def run_headscale_command(args: argparse.Namespace) -> int:
    """Handle parsed Headscale reference commands; never contact a server."""
    action = args.headscale_action
    workspace = args.workspace
    dry_run = bool(args.dry_run)
    if action == "list":
        for item in _lazy("list_servers")(workspace):
            print(f"{item.name}\t{item.url}\t{item.origin}")
        return 0
    if action == "show":
        item = _lazy("resolve_server")(args.reference, workspace)
        print(f"id: {item.id}\nname: {item.name}\nurl: {item.url}\norigin: {item.origin}")
        if item.onboarding_url:
            print(f"onboarding_url: {item.onboarding_url}")
        return 0
    if action == "onboarding":
        item = _lazy("resolve_server")(args.reference, workspace)
        if not item.onboarding_url:
            raise ValueError("No onboarding URL is saved for this server")
        print(item.onboarding_url)
        return 0

    headscale_server = _lazy("HeadscaleServer")
    if action == "add":
        name = _lazy("_validate_name")(args.name)
        validate_url = _lazy("_validate_url")
        url = validate_url(args.url, "Server URL")
        onboarding_url = validate_url(args.onboarding_url, "Onboarding URL", allow_path=True) if args.onboarding_url else None
        record = headscale_server(str(_lazy("uuid").uuid4()), name, url, args.origin, onboarding_url)

        def add_record(records):
            if any(item.name.casefold() == name.casefold() for item in records):
                raise ValueError("A Headscale server with that name already exists")
            return (None if dry_run else records + [record]), record

        if dry_run:
            if any(item.name.casefold() == name.casefold() for item in _lazy("list_servers")(workspace)):
                raise ValueError("A Headscale server with that name already exists")
            result = record
        else:
            result = _lazy("mutate_servers")(workspace, add_record)
        print(f"{'Would add' if dry_run else 'Added'} {result.name} ({result.url})")
        return 0

    reference = args.reference
    selected = _lazy("resolve_server")(reference, workspace)
    if action == "rename":
        name = _lazy("_validate_name")(args.name)

        def rename_record(records):
            if selected not in records:
                raise ValueError("Headscale reference changed; inspect it before renaming")
            if any(item.id != selected.id and item.name.casefold() == name.casefold() for item in records):
                raise ValueError("A Headscale server with that name already exists")
            renamed = headscale_server(selected.id, name, selected.url, selected.origin,
                                       selected.onboarding_url)
            changed = [headscale_server(r.id, name, r.url, r.origin, r.onboarding_url)
                       if r.id == selected.id else r for r in records]
            return (None if dry_run else changed), renamed

        if dry_run:
            if any(item.id != selected.id and item.name.casefold() == name.casefold()
                   for item in _lazy("list_servers")(workspace)):
                raise ValueError("A Headscale server with that name already exists")
            result = headscale_server(selected.id, name, selected.url, selected.origin,
                                      selected.onboarding_url)
        else:
            result = _lazy("mutate_servers")(workspace, rename_record)
        print(f"{'Would rename' if dry_run else 'Renamed'} {selected.name} to {result.name}")
        return 0
    if action == "remove":
        def remove_record(records):
            if selected not in records:
                raise ValueError("Headscale reference changed; inspect it before removal")
            changed = [r for r in records if r.id != selected.id]
            return (None if dry_run else changed), selected

        if not dry_run:
            _lazy("mutate_servers")(workspace, remove_record)
        print(f"{'Would remove' if dry_run else 'Removed'} local reference {selected.name}")
        return 0
    raise ValueError("Unknown Headscale command")
