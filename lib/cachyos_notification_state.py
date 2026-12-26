"""Private, metadata-only receipts for local workstation webhook delivery."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from lib.atomic_io import read_json_file, write_json_atomic
from lib.config import SetupConfig
from lib.notifications import (
    WebhookFailure,
    normalize_notification_level,
    parse_notification_args,
    webhook_failure_guidance,
)
from lib.remote_utils import is_dry_run
from lib.validation import validate_filesystem_path


def _path() -> Path:
    from lib.cachyos_refresh import _record_path

    path = _record_path().with_name("last-notification.json")
    validate_filesystem_path(str(path))
    if path.exists() or path.is_symlink():
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size > 8192):
            raise ValueError("Unsafe notification receipt")
    return path


def _configuration(config: SetupConfig, event_type: str = "setup") -> tuple[int, str]:
    from lib.notification_delivery import allowed, routes

    rules = routes()
    targets = parse_notification_args(
        config.notify_specs, config.notification_level,
        strict_https=config.notification_strict_https, ca_file=config.notification_ca_file,
    )
    # Match future observations to this selection without persisting endpoint
    # paths, query secrets, tokens, or exception output in the receipt.
    targets = [target for target in targets if allowed(rules, target, event_type)]
    canonical = sorted((target.type, target.target, target.level,
                        None if target.implicit_tls else target.strict_https) for target in targets)
    payload = [canonical, config.notification_ca_file] if config.notification_ca_file else canonical
    return len(targets), hashlib.sha256(json.dumps(payload).encode()).hexdigest()


def record_notification_result(
    config: SetupConfig, *, success: bool, delivered: bool, failures: set[WebhookFailure] | None = None,
    event_type: str = "setup", has_warnings: bool = False,
) -> None:
    """Save aggregate delivery evidence without changing successful setup state."""
    if config.dry_run or is_dry_run() or not config.notify_specs:
        return
    from lib.cachyos import validate_cachyos_config

    validate_cachyos_config(config)
    if type(success) is not bool or type(delivered) is not bool:
        raise ValueError("Notification outcomes must be boolean")
    count, digest = _configuration(config, event_type)
    level = normalize_notification_level(config.notification_level)
    suppressed = (
        not count
        or level == "off"
        or (success and not has_warnings and level in {"warning", "error"})
        or (success and has_warnings and level == "error")
    )
    delivery = "failed" if not delivered else "suppressed" if suppressed else "delivered"
    failure_categories = (
        sorted(WebhookFailure(reason) for reason in (failures or {WebhookFailure.UNKNOWN}))
        if delivery == "failed" else []
    )
    path = _path()
    # The first failed setup can notify before a successful selection exists.
    # Check newly created ancestors again before writing private metadata.
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    _path()
    write_json_atomic(str(path), {
        "schema_version": 2,
        **({"event_type": event_type} if event_type != "setup" else {}),
        "recorded_at": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
        "configuration_digest": digest,
        "target_count": count,
        "setup_succeeded": success,
        "delivery": delivery,
        "failure_categories": failure_categories,
    }, mode=0o600)


def collect_notification_health(config: SetupConfig) -> tuple[str, str]:
    """Observe the last matching setup attempt; never contact a receiver."""
    level = normalize_notification_level(config.notification_level)
    if level == "off":
        return "deferred", "Webhook delivery disabled by notification level; targets remain saved."
    try:
        path = _path()
        if not path.exists():
            return "deferred", "Webhook targets saved; no delivery receipt recorded yet. Receiver delivery is unverified."
        value = read_json_file(str(path), max_bytes=8192)
        fields = {"schema_version", "recorded_at", "configuration_digest", "target_count", "setup_succeeded", "delivery"}
        if (not isinstance(value, dict) or type(value.get("schema_version")) is not int
                or value["schema_version"] not in {1, 2}):
            raise ValueError("Invalid notification receipt schema")
        if value["schema_version"] == 2:
            fields.add("failure_categories")
            if value.get("event_type") == "maintenance.cachyos.update" and value.get("setup_succeeded") is False:
                fields.add("event_type")
        if (set(value) != fields
                or type(value["setup_succeeded"]) is not bool
                or type(value["target_count"]) is not int or not 0 <= value["target_count"] <= 4096
                or value["delivery"] not in {"delivered", "failed", "suppressed"}
                or not isinstance(value["configuration_digest"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", value["configuration_digest"])
                or not isinstance(value["recorded_at"], str) or len(value["recorded_at"]) > 40):
            raise ValueError("Invalid notification receipt")
        categories = value.get("failure_categories", [])
        if (not isinstance(categories, list) or len(categories) > len(WebhookFailure)
                or (value["schema_version"] == 2 and bool(categories) != (value["delivery"] == "failed"))):
            raise ValueError("Invalid webhook failure categories")
        failures = {WebhookFailure(category) for category in categories}
        if len(failures) != len(categories):
            raise ValueError("Duplicate webhook failure categories")
        recorded = datetime.fromisoformat(value["recorded_at"])
        if recorded.tzinfo is None or recorded > datetime.now(timezone.utc):
            raise ValueError("Invalid notification receipt timestamp")
        count, digest = _configuration(config, value.get("event_type", "setup"))
        if value["configuration_digest"] != digest or value["target_count"] != count:
            return "deferred", "Last webhook receipt belongs to a different target selection or policy; current delivery is unverified."
        # During a new setup the doctor runs before its notification. A prior
        # result must not qualify the newly completed setup's notification.
        receipt_path = path.with_name("last-report.json")
        if receipt_path.exists() or receipt_path.is_symlink():
            info = receipt_path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o077 or info.st_size > 262144):
                raise ValueError("Unsafe setup receipt")
            receipt = read_json_file(str(receipt_path), max_bytes=262144)
            completed = datetime.fromisoformat(receipt["completed_at"])
            if completed.tzinfo is None:
                raise ValueError("Invalid setup receipt timestamp")
            if recorded < completed:
                return "deferred", "Webhook receipt predates the latest completed setup; its notification delivery is unverified."
        if value["delivery"] == "suppressed":
            if not count:
                return "deferred", "Setup notifications suppressed by destination filters."
            if not value["setup_succeeded"] or level not in {"warning", "error"}:
                raise ValueError("Inconsistent notification receipt")
            return "deferred", "Latest successful setup notification suppressed by delivery level; no receiver delivery attempted."
        if not count:
            raise ValueError("No eligible destinations")
        if value["delivery"] == "failed":
            if failures == {WebhookFailure.CERTIFICATE_WARNING}:
                return "deferred", f"Warning: Last setup webhook delivery incomplete. {webhook_failure_guidance(failures)}"
            return "failed", f"Last setup webhook delivery incomplete. {webhook_failure_guidance(failures)}"
        outcome = "successful" if value["setup_succeeded"] else "failed"
        return "available", f"Last {outcome} setup result accepted by all {count} configured webhook targets; downstream processing is not verified."
    except FileNotFoundError:
        return "deferred", "Webhook delivery receipt unavailable; receiver delivery is unverified."
    except OSError:
        return "deferred", "Webhook delivery receipt unreadable; receiver delivery is unverified."
    except (ValueError, KeyError, TypeError, AttributeError):
        return "failed", "Webhook delivery receipt unsafe or invalid; inspect local state before relying on delivery evidence."
