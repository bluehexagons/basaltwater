"""Bounded, validated event storage for the basaltwater web panel."""

from __future__ import annotations

from collections.abc import Sequence
import hashlib
import json
import math
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from lib.atomic_io import write_text_atomic
from lib.machine_state import can_manage_auditd
from lib.types import JSON, JSONDict
from lib.validation import validate_filesystem_path


WEB_PANEL_DATA_DIR = "/var/lib/basaltwater/web-panel"
WEB_PANEL_AUDIT_DIR = f"{WEB_PANEL_DATA_DIR}/audit"
WEB_PANEL_AUDIT_SNAPSHOT = f"{WEB_PANEL_AUDIT_DIR}/events.json"
WEB_PANEL_NOTIFICATION_DIR = f"{WEB_PANEL_DATA_DIR}/notifications"
WEB_PANEL_NOTIFICATION_LOG = f"{WEB_PANEL_NOTIFICATION_DIR}/events.jsonl"
WEB_PANEL_NOTIFICATION_ACKNOWLEDGMENTS = (
    f"{WEB_PANEL_NOTIFICATION_DIR}/acknowledgments.json"
)
WEB_PANEL_INGEST_TOKEN = "/etc/basaltwater/web-panel/notification-ingest.token"
WEB_PANEL_NOTIFICATION_ENDPOINT = "/api/v1/notifications"
NOTIFICATION_ACK_ACTION = "/actions/notifications/acknowledge"

_MAX_FILE_BYTES = 5 * 1024 * 1024
_MAX_ACK_BYTES = 128 * 1024
_MAX_NOTIFICATION_BYTES = 32 * 1024
_MAX_NOTIFICATION_EVENTS = 100
_MAX_AUDIT_EVENTS = 100
_MAX_AUDIT_ISSUES = 10
_MAX_AUDIT_SUPPRESSED_EVENTS = 1_000_000
_MAX_DATA_DEPTH = 6
_MAX_DATA_ITEMS = 100
_MAX_AUDIT_SNAPSHOT_AGE = timedelta(minutes=15)
_MAX_AUDIT_CLOCK_SKEW = timedelta(minutes=5)
_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
_EVENT_ID_CHARACTERS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
)


def _bounded_string(
    value: object,
    name: str,
    *,
    maximum: int,
    required: bool = True,
) -> str:
    if not isinstance(value, str) or (required and not value.strip()):
        raise ValueError(f"{name} must be a non-empty string")
    if len(value) > maximum:
        raise ValueError(f"{name} exceeds its size limit")
    if any(ord(character) < 32 and character not in "\n\t" for character in value):
        raise ValueError(f"{name} contains control characters")
    return value


def _validated_json(value: object, *, depth: int = 0) -> JSON:
    if depth > _MAX_DATA_DEPTH:
        raise ValueError("notification data is nested too deeply")
    if value is None or isinstance(value, (str, bool, int)):
        if isinstance(value, str):
            return _bounded_string(
                value,
                "notification data value",
                maximum=2048,
                required=False,
            )
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("notification data contains a non-finite number")
        return value
    if isinstance(value, list):
        if len(value) > _MAX_DATA_ITEMS:
            raise ValueError("notification data list has too many items")
        return [_validated_json(item, depth=depth + 1) for item in value]
    if isinstance(value, dict):
        if len(value) > _MAX_DATA_ITEMS:
            raise ValueError("notification data object has too many fields")
        result: JSONDict = {}
        for key, item in value.items():
            safe_key = _bounded_string(
                key,
                "notification data field",
                maximum=128,
            )
            result[safe_key] = _validated_json(item, depth=depth + 1)
        return result
    raise ValueError("notification data contains an unsupported value")


def validate_notification_payload(value: object) -> JSONDict:
    """Return a canonical schema-v2 notification suitable for local storage."""

    schema_version = (
        value.get("schema_version") if isinstance(value, dict) else None
    )
    if (
        not isinstance(value, dict)
        or not isinstance(schema_version, int)
        or isinstance(schema_version, bool)
        or schema_version != 2
    ):
        raise ValueError("notification must use schema_version 2")
    event = value.get("event")
    operator = value.get("operator")
    data = value.get("data", {})
    if not isinstance(event, dict) or not isinstance(operator, dict):
        raise ValueError("notification event and operator must be objects")
    if not isinstance(data, dict):
        raise ValueError("notification data must be an object")

    event_type = _bounded_string(event.get("type"), "event.type", maximum=128)
    state = _bounded_string(event.get("state"), "event.state", maximum=16)
    status = _bounded_string(event.get("status"), "event.status", maximum=16)
    if state not in {"firing", "resolved", "success"}:
        raise ValueError("event.state is invalid")
    if status not in {"good", "info", "warning", "error"}:
        raise ValueError("event.status is invalid")
    deduplication_key = event.get("deduplication_key")
    if deduplication_key is not None:
        deduplication_key = _bounded_string(
            deduplication_key,
            "event.deduplication_key",
            maximum=256,
        )
    event_id = event.get("id")
    if event_id is not None:
        event_id = _bounded_string(event_id, "event.id", maximum=64)
        if len(event_id) < 16 or any(
            character not in _EVENT_ID_CHARACTERS for character in event_id
        ):
            raise ValueError("event.id is invalid")
    occurred_at = event.get("occurred_at")
    if occurred_at is not None:
        occurred_at = _bounded_string(
            occurred_at,
            "event.occurred_at",
            maximum=64,
        )
        try:
            occurred_time = datetime.fromisoformat(occurred_at)
        except ValueError as exc:
            raise ValueError("event.occurred_at is invalid") from exc
        if occurred_time.tzinfo is None or occurred_time.utcoffset() is None:
            raise ValueError("event.occurred_at is invalid")

    actions = operator.get("suggested_actions", [])
    if not isinstance(actions, list) or len(actions) > 10:
        raise ValueError("operator.suggested_actions is invalid")
    safe_actions = [
        _bounded_string(action, "suggested action", maximum=500)
        for action in actions
    ]
    safe_event: JSONDict = {
        "type": event_type,
        "state": state,
        "status": status,
        "deduplication_key": deduplication_key,
    }
    if event_id is not None:
        safe_event["id"] = event_id
    if occurred_at is not None:
        safe_event["occurred_at"] = occurred_at
    canonical: JSONDict = {
        "schema_version": 2,
        "event": safe_event,
        "operator": {
            "subject": _bounded_string(
                operator.get("subject"), "operator.subject", maximum=200
            ),
            "job": _bounded_string(
                operator.get("job"), "operator.job", maximum=100
            ),
            "system": _bounded_string(
                operator.get("system"), "operator.system", maximum=255
            ),
            "what_happened": _bounded_string(
                operator.get("what_happened"),
                "operator.what_happened",
                maximum=4000,
            ),
            "suggested_actions": safe_actions,
            "details": _bounded_string(
                operator.get("details", ""),
                "operator.details",
                maximum=8000,
                required=False,
            ),
        },
        "data": _validated_json(data),
    }
    if len(json.dumps(canonical, separators=(",", ":")).encode("utf-8")) > (
        _MAX_NOTIFICATION_BYTES
    ):
        raise ValueError("notification exceeds its storage size limit")
    return canonical


def _read_regular_text(path: str, *, maximum: int = _MAX_FILE_BYTES) -> str | None:
    try:
        if os.path.islink(path) or not os.path.isfile(path):
            return None
        if not 0 < os.path.getsize(path) <= maximum:
            return None
        with open(path, "rb") as file_obj:
            content = file_obj.read(maximum + 1)
        if len(content) > maximum:
            return None
        return content.decode("utf-8", errors="strict")
    except (OSError, UnicodeDecodeError):
        return None


def load_ingest_token(path: str = WEB_PANEL_INGEST_TOKEN) -> str:
    """Load a fixed-format bearer token without accepting unsafe file types."""

    content = _read_regular_text(path, maximum=512)
    token = content.strip() if content is not None else ""
    if not 32 <= len(token) <= 256 or any(
        character not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
        for character in token
    ):
        raise RuntimeError("Notification ingest token is missing or invalid")
    return token


def load_audit_snapshot(
    path: str = WEB_PANEL_AUDIT_SNAPSHOT,
    *,
    now: datetime | None = None,
    system_type: str | None = None,
    audit_applicable: bool | None = None,
) -> dict[str, Any]:
    """Load the root-exported audit snapshot, failing closed on malformed data."""

    # Determine applicability locally rather than trusting an old snapshot.
    # Inapplicable hosts need no audit freshness; storage still uses the timer.
    if audit_applicable is False:
        return {"status": "not_applicable", "issues": [], "events": []}
    if audit_applicable is None:
        applicable = (
            can_manage_auditd("auto")
            if system_type is None
            else can_manage_auditd("auto", system_type)
        )
        if not applicable:
            return {"status": "not_applicable", "issues": [], "events": []}

    def unavailable(
        issue: str = "No valid audit snapshot is available.",
    ) -> dict[str, Any]:
        return {"status": "unavailable", "issues": [issue], "events": []}

    content = _read_regular_text(path)
    if content is None:
        return unavailable()
    try:
        payload = json.loads(content)
    except (RecursionError, ValueError):
        return unavailable()
    if not isinstance(payload, dict) or payload.get("version") != 1:
        return unavailable()
    status = payload.get("status")
    generated_at = payload.get("generated_at")
    events = payload.get("events")
    if status not in {"ok", "degraded", "unavailable"} or not isinstance(
        events, list
    ):
        return unavailable()
    def _bounded_count(field_name: str) -> int:
        raw_value = payload.get(field_name, 0)
        if (
            not isinstance(raw_value, int)
            or isinstance(raw_value, bool)
            or not 0 <= raw_value <= _MAX_AUDIT_SUPPRESSED_EVENTS
        ):
            return 0
        return raw_value

    suppressed_setup_events = _bounded_count("suppressed_setup_events")
    suppressed_maintenance_events = _bounded_count("suppressed_maintenance_events")
    suppressed_routine_module_events = _bounded_count(
        "suppressed_routine_module_events"
    )
    if (
        not isinstance(generated_at, str)
        or not generated_at
        or len(generated_at) > 64
        or any(ord(character) < 32 for character in generated_at)
    ):
        return unavailable("The audit snapshot has an invalid generation timestamp.")
    try:
        generated_time = datetime.fromisoformat(generated_at)
    except ValueError:
        return unavailable("The audit snapshot has an invalid generation timestamp.")
    if generated_time.tzinfo is None or generated_time.utcoffset() is None:
        return unavailable("The audit snapshot has an invalid generation timestamp.")
    reference_time = now or datetime.now(timezone.utc)
    if reference_time.tzinfo is None or reference_time.utcoffset() is None:
        raise ValueError("Audit snapshot reference time must include a timezone")
    generated_time = generated_time.astimezone(timezone.utc)
    reference_time = reference_time.astimezone(timezone.utc)
    if generated_time - reference_time > _MAX_AUDIT_CLOCK_SKEW:
        return unavailable("The audit snapshot generation timestamp is in the future.")

    issues = payload.get("issues", [])
    safe_issues: list[str] = []
    if isinstance(issues, list):
        safe_issues = [
            issue[:300]
            for issue in issues[:_MAX_AUDIT_ISSUES]
            if isinstance(issue, str)
            and issue
            and not any(ord(character) < 32 for character in issue)
        ]
    if status != "ok" and not safe_issues:
        safe_issues = ["Audit collection did not complete successfully."]
    if reference_time - generated_time > _MAX_AUDIT_SNAPSHOT_AGE:
        status = "degraded" if status == "ok" else status
        safe_issues = safe_issues[: _MAX_AUDIT_ISSUES - 1]
        safe_issues.append(
            "The audit snapshot is stale; it has not refreshed in more than "
            "15 minutes."
        )
    safe_events: list[JSONDict] = []
    for event in events[:_MAX_AUDIT_EVENTS]:
        if not isinstance(event, dict):
            continue
        key = event.get("key")
        meaning = event.get("meaning")
        timestamp = event.get("timestamp")
        if not all(isinstance(item, str) and item for item in (key, meaning, timestamp)):
            continue
        record: JSONDict = {
            "key": key[:64],
            "meaning": meaning[:200],
            "timestamp": timestamp[:64],
            "severity": "warning" if event.get("severity") == "warning" else "info",
        }
        for name in (
            "paths",
            "operations",
            "actors",
            "executables",
            "module_names",
            "outcomes",
            "login_context",
        ):
            values = event.get(name)
            if isinstance(values, list):
                record[name] = [
                    item[:512]
                    for item in values[:10]
                    if isinstance(item, str) and item
                ]
        safe_events.append(record)
    return {
        "status": status,
        "generated_at": generated_at,
        "issues": safe_issues,
        "events": safe_events,
        "suppressed_setup_events": suppressed_setup_events,
        "suppressed_maintenance_events": suppressed_maintenance_events,
        "suppressed_routine_module_events": suppressed_routine_module_events,
    }


def load_notification_events(
    path: str = WEB_PANEL_NOTIFICATION_LOG,
) -> list[JSONDict]:
    """Return the newest validated notification records from the bounded log."""

    content = _read_regular_text(path)
    if content is None:
        return []
    events: list[JSONDict] = []
    for line in content.splitlines()[-_MAX_NOTIFICATION_EVENTS:]:
        try:
            record = json.loads(line)
        except (RecursionError, ValueError):
            continue
        if not isinstance(record, dict):
            continue
        received_at = record.get("received_at")
        source_ip = record.get("source_ip")
        try:
            notification = validate_notification_payload(record.get("notification"))
        except ValueError:
            continue
        if not isinstance(received_at, str) or not isinstance(source_ip, str):
            continue
        received: JSONDict = {
            "received_at": received_at[:64],
            "source_ip": source_ip[:64],
            "notification": notification,
        }
        receipt_id = record.get("receipt_id")
        if isinstance(receipt_id, str) and _HEX32_RE.fullmatch(receipt_id):
            received["receipt_id"] = receipt_id
        events.append(received)
    return events


def notification_acknowledgments_path(
    log_path: str = WEB_PANEL_NOTIFICATION_LOG,
) -> str:
    """Place review acknowledgments beside the bounded notification log."""

    return os.path.join(os.path.dirname(log_path), "acknowledgments.json")


def notification_episode_token(record: dict[str, Any]) -> str:
    """Return a stable, opaque 32-hex identifier for one notification episode."""

    notification = record["notification"]
    event = notification["event"]
    operator = notification["operator"]
    key = event.get("deduplication_key")
    source = record.get("source_ip")
    if key and source and source != "unknown":
        parts = ["keyed", str(source), str(operator["system"]), str(event["type"]), str(key)]
    elif "receipt_id" in record:
        return record["receipt_id"]
    else:
        parts = [
            "single",
            str(record.get("received_at", "")),
            str(source or ""),
            str(operator["system"]),
            str(event["type"]),
            str(event.get("id") or ""),
            str(operator["subject"]),
            str(operator["what_happened"])[:256],
        ]
    return hashlib.sha256(
        json.dumps(parts, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:32]


def notification_receipt_marker(record: dict[str, Any]) -> str:
    """Return a 32-hex marker identifying a received notification record."""

    if "receipt_id" in record:
        return record["receipt_id"]
    # Preserve acknowledgments for receipts stored before receipt IDs were added.
    notification = record["notification"]
    event = notification["event"]
    operator = notification["operator"]
    parts = [
        str(record.get("received_at", "")),
        str(record.get("source_ip", "")),
        str(operator["system"]),
        str(event["type"]),
        str(event.get("id") or ""),
        str(operator["subject"]),
        str(operator["what_happened"])[:256],
    ]
    return hashlib.sha256(
        json.dumps(parts, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:32]


def load_notification_acknowledgments(
    path: str = WEB_PANEL_NOTIFICATION_ACKNOWLEDGMENTS,
) -> dict[str, dict[str, Any]]:
    """Load bounded operator review markers, failing closed on invalid files."""

    content = _read_regular_text(path, maximum=_MAX_ACK_BYTES)
    if content is None:
        return {}
    try:
        payload = json.loads(content)
    except (RecursionError, ValueError):
        return {}
    if not isinstance(payload, dict) or payload.get("version") != 1:
        return {}
    raw_episodes = payload.get("episodes")
    if not isinstance(raw_episodes, dict):
        return {}
    validated: dict[str, dict[str, Any]] = {}
    for token, entry in raw_episodes.items():
        if len(validated) >= _MAX_NOTIFICATION_EVENTS:
            break
        if (
            not isinstance(token, str)
            or not _HEX32_RE.fullmatch(token)
            or not isinstance(entry, dict)
        ):
            continue
        receipt = entry.get("receipt")
        received_at = entry.get("received_at")
        reviewed_at = entry.get("reviewed_at")
        count = entry.get("count", 1)
        if (
            not isinstance(receipt, str)
            or not _HEX32_RE.fullmatch(receipt)
            or not isinstance(received_at, str)
            or not 0 < len(received_at) <= 64
            or not isinstance(reviewed_at, str)
            or not 0 < len(reviewed_at) <= 64
            or type(count) is not int
            or not 1 <= count <= _MAX_NOTIFICATION_EVENTS
        ):
            continue
        validated[token] = {
            "receipt": receipt,
            "received_at": received_at,
            "reviewed_at": reviewed_at,
            "count": count,
        }
    return validated


def _parse_utc_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not 0 < len(value) <= 64:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def parse_notification_ack_targets(raw: str) -> list[tuple[str, str]]:
    """Parse bounded comma-separated ``episode:receipt`` review pairs."""

    if not isinstance(raw, str) or not raw:
        raise ValueError("Notification review targets must be non-empty")
    parts = raw.split(",")
    if len(parts) > _MAX_NOTIFICATION_EVENTS:
        raise ValueError("Too many notification review targets")
    targets: list[tuple[str, str]] = []
    for part in parts:
        episode, separator, receipt = part.partition(":")
        if (
            not separator
            or not _HEX32_RE.fullmatch(episode)
            or not _HEX32_RE.fullmatch(receipt)
        ):
            raise ValueError("Invalid notification review target")
        targets.append((episode, receipt))
    return targets


def unresolved_notification_alerts(
    newest_first: list[dict[str, Any]],
    *,
    acknowledgments: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Summarize unresolved warning/error episodes within retained history.

    Receipt order is authoritative: sender clocks and occurrence times are not
    trusted. Only explicit keys from the same source, system, and event type
    can coalesce or clear an episode. Unkeyed or unattributed events stand alone.
    Operator acknowledgments clear an episode through the reviewed receipt; any
    newer firing receipt reopens it immediately.
    """

    acks = acknowledgments if isinstance(acknowledgments, dict) else {}
    episodes: dict[tuple[object, ...], dict[str, Any]] = {}
    seen_markers: dict[tuple[str, str], int] = {}
    for index, record in enumerate(reversed(newest_first)):
        notification = record["notification"]
        event = notification["event"]
        operator = notification["operator"]
        key = event.get("deduplication_key")
        source = record.get("source_ip")
        keyed = bool(key and source and source != "unknown")
        identity = (
            (source, operator["system"], event["type"], key)
            if keyed else (index,)
        )
        if event["state"] != "firing" or event["status"] not in {"warning", "error"}:
            episodes.pop(identity, None)
            continue
        token = notification_episode_token(record)
        marker = notification_receipt_marker(record)
        seen_key = (token, marker)
        seen_count = seen_markers.get(seen_key, 0) + 1
        seen_markers[seen_key] = seen_count
        ack = acks.get(token)
        if isinstance(ack, dict) and ack.get("receipt") == marker:
            ack_count = ack.get("count", 1)
            if type(ack_count) is int and seen_count <= ack_count:
                episodes.pop(identity, None)
                continue
        previous = episodes.get(identity)
        episodes[identity] = {
            "record": record,
            "count": previous["count"] + 1 if previous else 1,
            "first_received_at": previous["first_received_at"] if previous else record["received_at"],
            "order": index,
            "episode_token": token,
            "receipt_marker": marker,
            "keyed": keyed,
        }
    return sorted(episodes.values(), key=lambda episode: episode["order"], reverse=True)


def acknowledge_notification_alerts(
    log_path: str = WEB_PANEL_NOTIFICATION_LOG,
    *,
    episode_token: str | None = None,
    receipt_marker: str | None = None,
    targets: Sequence[tuple[str, str]] | None = None,
    before_received_at: str | None = None,
    ack_path: str | None = None,
) -> int:
    """Mark one or all currently visible unresolved alerts as reviewed.

    Retains the underlying notification history untouched. Single-alert and
    exact-target bulk reviews check both the episode token and latest receipt
    marker so newly arrived reports (even within the same second) cannot be
    dismissed unseen. Programmatic cutoff reviews compare parsed UTC instants.
    """

    target_ack_path = ack_path or notification_acknowledgments_path(log_path)
    validate_filesystem_path(target_ack_path, must_exist=False)
    if os.path.lexists(target_ack_path) and (
        os.path.islink(target_ack_path) or not os.path.isfile(target_ack_path)
    ):
        raise RuntimeError(f"Refusing unsafe notification acknowledgments file: {target_ack_path}")
    parent = os.path.dirname(target_ack_path)
    if os.path.islink(parent) or not os.path.isdir(parent):
        raise RuntimeError(f"Notification acknowledgments directory is unavailable: {parent}")

    requested_counts: dict[tuple[str, str], int] | None = None
    cutoff_time: datetime | None = None
    if episode_token is not None:
        if targets is not None or before_received_at is not None:
            raise ValueError("Single notification review cannot combine bulk options")
        if not isinstance(episode_token, str) or not _HEX32_RE.fullmatch(episode_token):
            raise ValueError("Invalid notification episode identifier")
        if not isinstance(receipt_marker, str) or not _HEX32_RE.fullmatch(receipt_marker):
            raise ValueError("Invalid notification receipt marker")
    elif targets is not None:
        if before_received_at is not None:
            raise ValueError("Notification review cannot combine targets and cutoff")
        if not targets or len(targets) > _MAX_NOTIFICATION_EVENTS:
            raise ValueError("Invalid notification review targets")
        requested_counts = {}
        for token, marker in targets:
            if (
                not isinstance(token, str)
                or not _HEX32_RE.fullmatch(token)
                or not isinstance(marker, str)
                or not _HEX32_RE.fullmatch(marker)
            ):
                raise ValueError("Invalid notification review target")
            requested_counts[(token, marker)] = requested_counts.get((token, marker), 0) + 1
    elif before_received_at is not None:
        before_received_at = _bounded_string(
            before_received_at, "notification review cutoff", maximum=64
        )
        cutoff_time = _parse_utc_timestamp(before_received_at)
        if cutoff_time is None:
            raise ValueError("Invalid notification review cutoff")

    events = list(reversed(load_notification_events(log_path)))
    acks = load_notification_acknowledgments(target_ack_path)
    unresolved = unresolved_notification_alerts(events, acknowledgments=acks)

    marker_counts: dict[tuple[str, str], int] = {}
    retained_tokens: set[str] = set()
    for record in events:
        token = notification_episode_token(record)
        marker = notification_receipt_marker(record)
        retained_tokens.add(token)
        marker_counts[(token, marker)] = marker_counts.get((token, marker), 0) + 1

    reviewed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    acknowledged = 0
    for alert in unresolved:
        token = str(alert["episode_token"])
        marker = str(alert["receipt_marker"])
        received_at = str(alert["record"]["received_at"])
        if episode_token is not None:
            if token != episode_token or marker != receipt_marker:
                continue
        elif requested_counts is not None:
            remaining = requested_counts.get((token, marker), 0)
            if remaining <= 0:
                continue
            requested_counts[(token, marker)] = remaining - 1
        elif cutoff_time is not None:
            alert_time = _parse_utc_timestamp(received_at)
            if alert_time is None or alert_time > cutoff_time:
                continue
        max_count = min(
            marker_counts.get((token, marker), 1), _MAX_NOTIFICATION_EVENTS
        )
        if alert.get("keyed"):
            new_count = max_count
        else:
            existing = acks.get(token)
            previous_count = (
                existing["count"]
                if isinstance(existing, dict)
                and existing.get("receipt") == marker
                and type(existing.get("count")) is int
                else 0
            )
            new_count = min(previous_count + 1, max_count)
        acks[token] = {
            "receipt": marker,
            "received_at": received_at[:64],
            "reviewed_at": reviewed_at,
            "count": new_count,
        }
        acknowledged += 1
        if episode_token is not None:
            break

    pruned = {
        token: entry
        for token, entry in acks.items()
        if token in retained_tokens
    }
    if acknowledged or pruned != acks:
        content = json.dumps(
            {"version": 1, "episodes": pruned},
            separators=(",", ":"),
            sort_keys=True,
        ) + "\n"
        write_text_atomic(target_ack_path, content, mode=0o600)
    return acknowledged


def append_notification_event(
    notification: JSONDict,
    source_ip: str,
    *,
    path: str = WEB_PANEL_NOTIFICATION_LOG,
) -> bool:
    """Append one new notification, returning false for a duplicate event ID."""

    notification = validate_notification_payload(notification)
    source_ip = _bounded_string(
        source_ip,
        "notification source address",
        maximum=64,
    )
    validate_filesystem_path(path, must_exist=False)
    if os.path.lexists(path) and (os.path.islink(path) or not os.path.isfile(path)):
        raise RuntimeError(f"Refusing unsafe notification log: {path}")
    parent = os.path.dirname(path)
    if os.path.islink(parent) or not os.path.isdir(parent):
        raise RuntimeError(f"Notification log directory is unavailable: {parent}")
    record: JSONDict = {
        "received_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "receipt_id": secrets.token_hex(16),
        "source_ip": source_ip[:64],
        "notification": notification,
    }
    events = load_notification_events(path)
    event = notification.get("event")
    event_id = event.get("id") if isinstance(event, dict) else None
    if isinstance(event_id, str):
        for existing in events:
            existing_notification = existing.get("notification")
            existing_event = (
                existing_notification.get("event")
                if isinstance(existing_notification, dict)
                else None
            )
            if (
                isinstance(existing_event, dict)
                and existing_event.get("id") == event_id
            ):
                return False
    events.append(record)
    events = events[-_MAX_NOTIFICATION_EVENTS:]
    content = "".join(
        json.dumps(event, separators=(",", ":"), sort_keys=True) + "\n"
        for event in events
    )
    write_text_atomic(path, content, mode=0o600)
    return True
