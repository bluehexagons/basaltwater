"""Manage this sender's saved destinations independently of provisioning."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import replace
import http.client
import os
from typing import Any, Iterator
from urllib.parse import urlsplit

from lib import notification_delivery as delivery
from common.notification_retry import configure_notification_retry
from lib.atomic_io import write_json_atomic
from lib.cachyos import is_cachyos
from lib.interactive_setup import prompt_for_webhook_targets
from lib.notification_certificates import describe_trust, renew_trust
from lib.notifications import (
    Notification, NotificationConfig, NotificationSender, _panel_context_for_target,
    _webhook_request_target, _webhook_ssl_context, validate_notification_args,
)
from lib.validation import validate_positive_integer


def add_notify_subparser(subparsers: Any) -> None:
    parser = subparsers.add_parser("notify", help="Manage local notification delivery and trust")
    actions = parser.add_subparsers(dest="notify_action", required=True)
    actions.add_parser("list", help="List redacted destinations and filters")
    actions.add_parser("status", help="Show this account's delivery results and queue")
    test = actions.add_parser("test", help="Send one test event per enabled destination")
    test.add_argument("index", type=validate_positive_integer, nargs="?")
    test.add_argument("--probe-only", action="store_true", help="Only verify HTTPS, without credentials or events")
    flush = actions.add_parser("flush", help="Retry due events for this account")
    flush.add_argument("--force", action="store_true", help="Retry before the next scheduled attempt")
    trust = actions.add_parser("trust", help="Inspect or rotate receiver trust")
    commands = trust.add_subparsers(dest="trust_action", required=True)
    commands.add_parser("list", help="Inspect cached CA fingerprints and expiry offline")
    renew = commands.add_parser("renew", help="Verify a replacement CA and pin this panel to its PEM hash")
    renew.add_argument("index", type=validate_positive_integer)
    renew.add_argument("--sha256", required=True, help="Independently verified SHA-256 of the public PEM")
    for name in ("add", "replace", "remove", "disable", "enable", "filter"):
        command = actions.add_parser(name, help=f"{name.capitalize()} a saved destination")
        if name != "add":
            command.add_argument("index", type=validate_positive_integer)
        if name in ("add", "replace"):
            command.add_argument("kind", choices=("webhook", "web-panel", "lan-panel", "mailbox"))
        if name == "filter":
            command.add_argument("events", nargs="+", help="Exact event types or trailing * patterns")


class _UsageError(ValueError):
    """An explicitly safe diagnostic."""


def _selected(targets: list[NotificationConfig], index: int) -> NotificationConfig:
    if not 1 <= index <= len(targets):
        raise _UsageError("Choose a destination number from notify list")
    return targets[index - 1]


def _probe(target: NotificationConfig) -> str:
    if target.type == "mailbox" or not target.target.lower().startswith("https://"):
        return "skipped (no HTTPS listener)"
    url, _, digest = _webhook_request_target(target.target)
    parsed = urlsplit(url)
    tls = _panel_context_for_target(url, digest, enroll=False, automatic=target.auto_enroll)
    # A diagnostic must verify the listener even on an opted-out sender.
    peer = http.client.HTTPSConnection(parsed.hostname, parsed.port or 443, timeout=10,
                                      context=tls or _webhook_ssl_context(True, target.ca_file))
    try:
        peer.connect()
        if peer.sock is not None:
            expiry = peer.sock.getpeercert().get("notAfter")
            if isinstance(expiry, str):
                return f"TLS verified, listener certificate expires {expiry}"
        return "TLS verified"
    finally:
        peer.close()


def _inspect(args: argparse.Namespace) -> int:
    targets = delivery.saved_targets()
    rules = delivery.routes()
    status = args.notify_action == "status"
    state = delivery.snapshot() if status else {}
    if status:
        print(f"Pending {len(state['pending'])}, discarded {state['discarded']}")
    if not targets:
        print("No notification destinations configured")
        return int(args.notify_action == "test")
    if getattr(args, "index", None):
        _selected(targets, args.index)
    failed = False
    for index, target in enumerate(targets, 1):
        if getattr(args, "index", None) and index != args.index:
            continue
        rule = rules.get(delivery.key(target), {"enabled": True, "events": ["*"]})
        active = rule["enabled"] and target.level != "off"
        print(f"{index}. {target}  {'enabled' if active else 'disabled'}  "
              f"level={target.level}  events={','.join(rule['events'])}")
        if status:
            row = state["history"].get(delivery.key(target), {})
            pending = sum(item["destination"] == delivery._policy_key(target) for item in state["pending"])
            print(f"   Last success {row.get('last_success', 'none')}  "
                  f"last failure {row.get('last_failure_at', 'none')} {row.get('last_failure', '')}  pending {pending}")
        elif args.notify_action == "trust":
            print("   " + describe_trust(target))
        elif args.notify_action == "test":
            if not active:
                print("   skipped (disabled)")
                continue
            if args.probe_only:
                try:
                    print("   " + _probe(target))
                except (OSError, ValueError, RuntimeError, http.client.HTTPException):
                    print("   TLS probe failed, check receiver availability and notify trust list")
                    failed = True
            else:
                failures = set()
                event = Notification("Notification test", "notify", "info", "Sender connectivity test.",
                                     event_type="notification.test")
                ok = NotificationSender([target], test=True, webhook_failures=failures).send(event)
                print("   accepted" if ok else "   failed " + ", ".join(sorted(failures)))
                failed |= not ok
    return int(failed)


@contextmanager
def _selection() -> Iterator[tuple[list[list[str]], Any]]:
    """Serialize changes with setup and retain every unrelated option."""
    if is_cachyos():
        from common.cachyos_t3 import setup_completion_lock
        from lib.cachyos_refresh import _parse_saved_arguments, _record_path, load_saved_setup, saved_setup_record

        with setup_completion_lock(load_saved_setup()[1]):
            _, config = load_saved_setup()

            def save(specs: list[list[str]]) -> None:
                record = saved_setup_record(replace(config, notify_specs=specs))
                _parse_saved_arguments(record["arguments"])
                if specs and not config.notify_specs:
                    configure_notification_retry(config)
                write_json_atomic(str(_record_path()), record, mode=0o600)

            yield list(config.notify_specs or []), save
    else:
        from lib.machine_state import STATE_DIR, load_setup_config, save_setup_config
        from lib.operation_state import OperationStateStore

        if os.geteuid() != 0:
            raise _UsageError("Run notification management as root on the Debian sender")
        with OperationStateStore(os.path.join(STATE_DIR, "setup-operation.json")).ownership() as store:
            saved = load_setup_config()
            if store.load() or not saved:
                raise _UsageError("Finish setup or recovery before editing notification settings")
            def save_system(specs: list[list[str]]) -> None:
                if specs and not saved.get("notify_specs"):
                    from lib.config import SetupConfig
                    configure_notification_retry(SetupConfig.from_dict("localhost", saved["system_type"], saved))
                save_setup_config({**saved, "notify_specs": specs})

            yield list(saved.get("notify_specs") or []), save_system


def _manage(args: argparse.Namespace) -> None:
    action = args.notify_action
    with _selection() as (specs, save):
        validate_notification_args(specs)
        targets = delivery.saved_targets()
        if list(dict.fromkeys(item[1].strip() for item in specs)) != [item.target for item in targets]:
            raise _UsageError("Saved notification settings disagree, reconcile the sender with setup")
        rules = delivery.routes()
        selected = _selected(targets, args.index) if action != "add" else None
        if action in ("enable", "disable", "filter"):
            assert selected
            rule = rules.setdefault(delivery.key(selected), {"enabled": True, "events": ["*"]})
            if action == "filter":
                rule["events"] = list(dict.fromkeys(args.events))
                delivery.validate_rule(rule)
            else:
                rule["enabled"] = action == "enable"
            delivery.save_routes(rules)
            return
        # Normalize duplicate spellings in the same order as the sender.
        result = [["mailbox" if item.type == "mailbox" else "webhook", item.target] for item in targets]
        if action == "remove":
            result.pop(args.index - 1)
        else:
            if action == "trust":
                assert selected
                new = ["webhook", renew_trust(selected, args.sha256)]
            else:
                if args.kind == "mailbox":
                    if is_cachyos():
                        raise _UsageError("CachyOS supports webhook and panel destinations only")
                    new = ["mailbox", input("Mailbox address: ").strip()]
                else:
                    entries = [[args.kind, "-"]]
                    prompt_for_webhook_targets(entries)
                    new = entries[0]
                validate_notification_args([new])
            if new in result and (not selected or selected.target != new[1]):
                raise _UsageError("That destination is already saved")
            if new[0] == "webhook":
                from lib.cachyos_refresh import _merge_webhooks, _panel_origin
                merged = _merge_webhooks(result, [new])
                same_panel = selected and _panel_origin(result[args.index - 1]) == _panel_origin(new)
                if not same_panel and any(item not in merged for item in result):
                    raise _UsageError("That panel already has a destination. Use notify replace with its number")
            if selected:
                result[args.index - 1] = new
                prior = rules.get(delivery.key(selected))
                if prior:
                    # Install restrictions before making a new receiver visible.
                    rules[delivery.key(NotificationConfig.from_string(":".join(new)))] = prior
                    delivery.save_routes(rules)
            else:
                result.append(new)
        validate_notification_args(result)
        save(result)


def run_notify_command(args: argparse.Namespace) -> int:
    try:
        if args.notify_action == "flush":
            sent, failed = delivery.flush(force=args.force)
            print(f"Retried {sent + failed}, accepted {sent}, failed {failed}")
            return int(bool(failed))
        if args.notify_action in ("list", "status", "test") or getattr(args, "trust_action", None) == "list":
            return _inspect(args)
        _manage(args)
        print("Saved local notification settings")
        return 0
    except _UsageError as exc:
        print(f"Error: {exc}")
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, EOFError, http.client.HTTPException):
        print("Notification command failed. Check the saved selection, permissions, receiver and trust settings.")
    return 1
