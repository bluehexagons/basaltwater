"""Private delivery records, event routing and bounded retries for saved receivers."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time
from typing import Any

from lib.atomic_io import read_json_file, write_json_atomic
from lib.cachyos import is_cachyos
from lib.notifications import (
    DeliveryIssue, Notification, NotificationConfig, NotificationSender, WebhookFailure,
    _should_deliver, notification_configs_from_state, parse_notification_args,
)
from lib.setup_directories import directory_fd

_LIMIT = 16 * 1024 * 1024
_MAX_EVENT = 128 * 1024
_MAX_PENDING = 100
_TTL = 7 * 86400
_PATTERN = re.compile(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,79}\*?|\*")


def saved_targets() -> list[NotificationConfig]:
    """Read the active sender's selection without following controller caches."""
    if is_cachyos():
        from lib.cachyos_refresh import load_saved_setup
        _, config = load_saved_setup()
        return parse_notification_args(
            config.notify_specs, config.notification_level,
            config.notification_strict_https, config.notification_ca_file,
        )
    from lib.machine_state import load_notification_state
    return notification_configs_from_state(load_notification_state())


def key(config: NotificationConfig) -> str:
    return hashlib.sha256(config.target.encode()).hexdigest()


def _policy_key(config: NotificationConfig) -> str:
    policy = [key(config), config.strict_https, config.implicit_tls, config.ca_file]
    return hashlib.sha256(json.dumps(policy).encode()).hexdigest()


def _directory() -> Path:
    if is_cachyos():
        from lib.cachyos_refresh import _record_path
        return _record_path().parent / "notification-delivery"
    if os.geteuid() == 0:
        return Path("/var/lib/basaltwater/notification-delivery")
    return Path.home() / ".local/state/basaltwater/notification-delivery"


def _routes_path() -> Path:
    if is_cachyos():
        return _directory().parent / "notification-routes.json"
    return Path("/etc/basaltwater/notification-routes.json")


def validate_rule(rule: dict[str, Any]) -> None:
    if (not isinstance(rule, dict) or set(rule) != {"enabled", "events"}
            or type(rule["enabled"]) is not bool or not isinstance(rule["events"], list)
            or not 1 <= len(rule["events"]) <= 64
            or any(not isinstance(item, str) or not _PATTERN.fullmatch(item) for item in rule["events"])):
        raise ValueError("Invalid notification filter")


def routes() -> dict[str, Any]:
    path = _routes_path()
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {}
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != (os.geteuid() if is_cachyos() else 0)
            or info.st_mode & 0o022):
        raise ValueError("Unsafe notification filters")
    rules = read_json_file(str(path), max_bytes=1024 * 1024)
    if not isinstance(rules, dict):
        raise ValueError("Invalid notification filters")
    for digest, rule in rules.items():
        if not re.fullmatch("[a-f0-9]{64}", digest):
            raise ValueError("Invalid notification destination key")
        validate_rule(rule)
    return rules


def save_routes(rules: dict[str, Any]) -> None:
    path = _routes_path()
    for rule in rules.values():
        validate_rule(rule)
    with directory_fd(str(path.parent)) as descriptor:
        info = os.fstat(descriptor)
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise ValueError("Unsafe notification filter directory")
        write_json_atomic(str(path), rules, mode=0o600 if is_cachyos() else 0o644, max_bytes=1024 * 1024)


def allowed(rules: dict[str, Any], config: NotificationConfig, event: str) -> bool:
    rule = rules.get(key(config))
    return rule is None or (rule["enabled"] and any(
        event.startswith(item[:-1]) if item.endswith("*") else event == item for item in rule["events"]
    ))


def _path(create: bool = False) -> Path:
    path = _directory()
    with directory_fd(str(path), create=create, mode=0o700) as descriptor:
        info = os.fstat(descriptor)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("Unsafe notification history directory")
    return path / "delivery.json"


@contextmanager
def _lock(name: str, *, wait: bool = True) -> Iterator[None]:
    """Share locks even when a service runs with systemd PrivateTmp."""
    with directory_fd(str(_path(create=True).parent)) as directory:
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        descriptor = os.open(name, flags, 0o600, dir_fd=directory)
        try:
            info = os.fstat(descriptor)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077 or info.st_nlink != 1):
                raise ValueError("Unsafe notification lock")
            fcntl.flock(descriptor, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            yield
        finally:
            os.close(descriptor)


def _valid_history(row: Any) -> bool:
    if not isinstance(row, dict) or type(row.get("previous_failures")) is not int or row["previous_failures"] < 0:
        return False
    if row["previous_failures"] or "last_failure" in row or "last_failure_at" in row:
        if row.get("last_failure") not in tuple(WebhookFailure) or "last_failure_at" not in row:
            return False
    for field in ("last_attempt", "last_success", "last_failure_at"):
        if field != "last_attempt" and field not in row:
            continue
        stamp = row.get(field)
        if not isinstance(stamp, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00", stamp):
            return False
    return True


def snapshot() -> dict[str, Any]:
    try:
        path = _path()
        info = path.lstat()
        if info.st_uid != os.geteuid() or info.st_mode & 0o077 or not stat.S_ISREG(info.st_mode):
            raise ValueError("Unsafe notification history")
        value = read_json_file(str(path), max_bytes=_LIMIT)
    except FileNotFoundError:
        return {"history": {}, "pending": [], "discarded": 0}
    if (not isinstance(value, dict) or not isinstance(value.get("history"), dict)
            or not isinstance(value.get("pending"), list) or type(value.get("discarded")) is not int):
        raise ValueError("Invalid notification history")
    pending = value["pending"]
    value["pending"] = [row for row in pending if isinstance(row, dict) and isinstance(row.get("event"), dict)
                        and isinstance(row.get("destination"), str)
                        and all(type(row.get(field)) is int for field in ("due", "expires", "attempt"))]
    value["discarded"] += len(pending) - len(value["pending"])
    # Never print or forward arbitrary text from damaged history. Keep
    # independent outcomes and pending deliveries usable.
    value["history"] = {digest: row for digest, row in value["history"].items()
                        if re.fullmatch("[a-f0-9]{64}", digest) and _valid_history(row)}
    return value


def _write(state: dict[str, Any]) -> None:
    write_json_atomic(str(_path(create=True)), state, max_bytes=_LIMIT, indent=None)


def with_recovery(config: NotificationConfig, event: Notification) -> Notification:
    """Only tell this panel about its own previous failed deliveries."""
    if config.type != "web-panel":
        return event
    record = snapshot()["history"].get(key(config), {})
    if not record.get("previous_failures"):
        return event
    recovery = {field: record[field] for field in ("previous_failures", "last_failure_at", "last_failure")}
    return replace(event, data={**(event.data or {}), "sender_delivery": recovery})


def record(config: NotificationConfig, event: Notification, failure: WebhookFailure | None,
           *, retryable: bool = False, replay: bool = False) -> None:
    """Apply one outcome under a short lock. Network I/O stays outside it."""
    now = int(time.time())
    timestamp = datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds")
    with _lock("state.lock"):
        state = snapshot()
        history = state["history"]
        row = history.setdefault(key(config), {})
        row["last_attempt"] = timestamp
        if failure:
            row.update(last_failure_at=timestamp, last_failure=failure.value,
                       previous_failures=row.get("previous_failures", 0) + 1)
        else:
            row.update(last_success=timestamp, previous_failures=0)
        if len(history) > 512:
            del history[min(history, key=lambda item: history[item]["last_attempt"])]
        pending = state["pending"]
        if event.dedup_key and not replay:
            # A late replay must not reopen an incident that already recovered.
            pending[:] = [item for item in pending if not (
                item["destination"] == _policy_key(config)
                and item["event"].get("dedup_key") == event.dedup_key
                and item["event"].get("event_type") == event.event_type
                and item["event"].get("event_id") != event.event_id
            )]
        existing = next((item for item in pending if item["destination"] == _policy_key(config)
                         and item["event"].get("event_id") == event.event_id), None)
        if existing:
            pending.remove(existing)
        if failure and retryable and event.event_type != "notification.test":
            attempt = existing["attempt"] + 1 if existing else 0
            expires = existing["expires"] if existing else now + _TTL
            payload = asdict(event)
            if (expires > now and len(json.dumps(payload, allow_nan=False)) <= _MAX_EVENT
                    and (existing or not replay)):
                pending.append(dict(destination=_policy_key(config), event=payload, attempt=attempt,
                                    due=now + min(3600, 300 * 2 ** min(attempt, 4)), expires=expires))
                if len(pending) > _MAX_PENDING:
                    pending.pop(0)
                    state["discarded"] += 1
            else:
                state["discarded"] += 1
        elif existing and failure:
            state["discarded"] += 1
        _write(state)


def flush(*, force: bool = False, issues_out: list[DeliveryIssue] | None = None) -> tuple[int, int]:
    """Recheck current receiver, trust policy and filters before each retry."""
    sent = failed = 0
    with _lock("replay.lock", wait=False):
        for item in snapshot()["pending"]:
            now = int(time.time())
            if not force and item["due"] > now and item["expires"] > now:
                continue
            targets = {_policy_key(config): config for config in saved_targets()}
            config = targets.get(item["destination"])
            try:
                payload = item["event"]
                if (not isinstance(payload.get("event_id"), str) or not isinstance(payload.get("occurred_at"), str)
                        or not isinstance(payload.get("event_type"), str) or item["attempt"] < 0):
                    raise ValueError("Incomplete retry event")
                event = Notification(**payload)
            except (TypeError, ValueError):
                event = None
            if item["expires"] <= now or config is None or event is None:
                with _lock("state.lock"):
                    current = snapshot()
                    if item in current["pending"]:
                        current["pending"].remove(item)
                        current["discarded"] += 1
                        _write(current)
                continue
            if (not _should_deliver(event, config.level)
                    or not allowed(routes(), config, event.event_type or event.job)):
                continue
            if item not in snapshot()["pending"]:
                continue
            sender = NotificationSender([config], replay=True, delivery_issues=issues_out)
            if sender.send(event):
                sent += 1
            else:
                failed += 1
            if sent + failed >= 10:
                break
    return sent, failed
