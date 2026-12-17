"""Centralized notification system for basaltwater.

Supports webhook and email notifications for important events.
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from importlib import import_module
from typing import TYPE_CHECKING, Any, Literal, Optional, cast

from lib.types import JSONDict

if TYPE_CHECKING:
    from logging import Logger
    import ssl
    import urllib.error
    import urllib.request
    from lib.notification_trust import PanelTrustError, panel_context

_LAZY_IMPORTS: dict[str, tuple[str, str | None]] = {
    "ssl": ("ssl", None),
    "LAN_FIRST_USE": ("lib.notification_trust", "LAN_FIRST_USE"),
    "LAN_SUFFIX": ("lib.notification_trust", "LAN_SUFFIX"),
    "PanelTrustError": ("lib.notification_trust", "PanelTrustError"),
    "lan_panel_context": ("lib.notification_trust", "lan_panel_context"),
    "panel_context": ("lib.notification_trust", "panel_context"),
    "split_panel_fragment": ("lib.notification_trust", "split_panel_fragment"),
    "validate_lan_panel": ("lib.notification_trust", "validate_lan_panel"),
    "validate_panel_pin": ("lib.notification_trust", "validate_panel_pin"),
}
DEBUG = 10
INFO = 20
WARNING = 30
ERROR = 40


def __getattr__(name: str) -> Any:
    if name == "_RejectWebhookRedirects":
        import urllib.request

        class _RejectWebhookRedirects(urllib.request.HTTPRedirectHandler):
            """Keep delivery and setup probes on the configured origin."""

            def redirect_request(
                self,
                req: urllib.request.Request,
                fp: Any,
                code: int,
                msg: str,
                headers: Any,
                newurl: str,
            ) -> None:
                del req, fp, code, msg, headers, newurl
                return None

        globals()[name] = _RejectWebhookRedirects
        return _RejectWebhookRedirects
    spec = _LAZY_IMPORTS.get(name)
    if spec is not None:
        module_name, attr_name = spec
        module = import_module(module_name)
        value = module if attr_name is None else getattr(module, attr_name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _lazy(name: str) -> Any:
    value = globals().get(name)
    if value is not None:
        return value
    return __getattr__(name)


def _log_event(logger: Logger, message: str, *, level: int, **kwargs: Any) -> None:
    from lib.logging_utils import log_event

    log_event(logger, message, level=level, **kwargs)


def _default_hostname() -> str:
    import socket

    return socket.gethostname()


def _default_event_id() -> str:
    from uuid import uuid4

    return uuid4().hex


def _default_occurred_at() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds")

NotificationStatus = Literal["good", "info", "warning", "error"]
NotificationState = Literal["firing", "resolved", "success"]
NotificationDeliveryPolicy = Literal["always", "signal"]
NotificationLevel = Literal["verbose", "normal", "warning", "error", "off"]
NotificationType = Literal["webhook", "web-panel", "mailbox"]
NOTIFICATION_TYPES: tuple[NotificationType, ...] = ("webhook", "web-panel", "mailbox")

NOTIFICATION_LEVELS: tuple[NotificationLevel, ...] = (
    "verbose",
    "normal",
    "warning",
    "error",
    "off",
)
DEFAULT_NOTIFICATION_LEVEL: NotificationLevel = "normal"

NETWORK_TIMEOUT_SECONDS = 30
NOTIFICATION_SCHEMA_VERSION = 2
_MAILBOX_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_BEARER_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{32,256}$")
_EVENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
_WEBHOOK_RETRY_DELAYS_SECONDS = (1.0, 3.0)
_WEBHOOK_RETRYABLE_STATUS_CODES = {408, 425, 429, 500, 502, 503, 504}
_MAX_RETRY_AFTER_SECONDS = 30


class WebhookFailure(StrEnum):
    """Categories safe to retain without receiver or exception details."""

    CA_FILE = "ca_file"
    PANEL_CA = "panel_ca"
    CERTIFICATE = "certificate"
    CERTIFICATE_WARNING = "certificate_warning"
    TLS = "tls"
    HTTP = "http"
    CONNECTION = "connection"
    UNKNOWN = "unknown"


_WEBHOOK_FAILURE_GUIDANCE = {
    WebhookFailure.PANEL_CA: "Panel CA enrollment failed. Check port 8442, the receiver certificate and saved CA trust.",
    WebhookFailure.CA_FILE: "The sender could not load the configured CA file. Check --notification-ca-file.",
    WebhookFailure.CERTIFICATE: "HTTPS certificate verification failed. Check the receiver hostname and chain. "
    "For a private CA, verify it independently and supply its PEM with --notification-ca-file. "
    "For a Basaltwater panel, use its full link with the CA hash or choose --notify lan-panel - on a trusted LAN.",
    WebhookFailure.TLS: "The HTTPS handshake failed. Check the receiver's TLS configuration.",
    WebhookFailure.HTTP: "The receiver returned an unsuccessful HTTP status. Check the endpoint and token.",
    WebhookFailure.CONNECTION: "The connection failed. Check DNS, routing, and receiver availability.",
    WebhookFailure.UNKNOWN: "Check receiver connectivity, target/token, and setup output locally.",
}


def webhook_failure_guidance(failures: Iterable[WebhookFailure]) -> str:
    """Describe delivery failures without revealing targets or exception details."""
    categories = sorted({
        WebhookFailure.CERTIFICATE if category == WebhookFailure.CERTIFICATE_WARNING else category
        for category in failures
    } or {WebhookFailure.UNKNOWN})
    return " ".join(_WEBHOOK_FAILURE_GUIDANCE[category] for category in categories)


class _WebhookCAError(RuntimeError):
    pass


def _classify_webhook_failure(error: Exception) -> WebhookFailure:
    import urllib.error

    ssl_mod = _lazy("ssl")
    if isinstance(error, _lazy("PanelTrustError")) and not isinstance(error.__cause__, ssl_mod.SSLCertVerificationError):
        return WebhookFailure.PANEL_CA
    if isinstance(error, _WebhookCAError):
        return WebhookFailure.CA_FILE
    cause = error.__cause__ if isinstance(error, RuntimeError) else error
    if isinstance(cause, urllib.error.HTTPError):
        return WebhookFailure.HTTP
    reason = cause.reason if isinstance(cause, urllib.error.URLError) else cause
    if isinstance(reason, ssl_mod.SSLCertVerificationError):
        return WebhookFailure.CERTIFICATE
    if isinstance(reason, ssl_mod.SSLError):
        return WebhookFailure.TLS
    if isinstance(cause, OSError):
        return WebhookFailure.CONNECTION
    return WebhookFailure.UNKNOWN


@dataclass
class NotificationConfig:
    """Configuration for a notification target."""
    
    type: NotificationType
    target: str = field(repr=False)
    level: NotificationLevel = DEFAULT_NOTIFICATION_LEVEL
    strict_https: bool | None = None
    ca_file: str | None = field(default=None, repr=False)
    implicit_tls: bool = field(init=False, default=False)
    auto_enroll: bool = field(init=False, default=False)

    def __post_init__(self) -> None:
        if isinstance(self.target, str):
            self.target = self.target.strip()
        self.level = normalize_notification_level(self.level)
        self.implicit_tls = self.strict_https is None and not self.ca_file and not self.has_panel_pin
        self.strict_https = normalize_notification_strict_https(self.strict_https, self.ca_file)
        if self.has_panel_pin:
            self.strict_https = True
        if self.type == "webhook" and isinstance(self.target, str) and is_panel_link(self.target):
            self.type = "web-panel"
        if self.type == "web-panel" and self.implicit_tls:
            try:
                _lazy("validate_lan_panel")(self.target)
            except ValueError:
                pass
            else:
                self.auto_enroll = True

    @property
    def has_panel_pin(self) -> bool:
        if self.type not in ("webhook", "web-panel") or not isinstance(self.target, str):
            return False
        _, pin = _lazy("split_panel_fragment")(self.target.partition("#")[2])
        return pin is not None
    
    def __str__(self) -> str:
        return f"{self.type}:{notification_target_summary(self.type, self.target)}"
    
    @classmethod
    def from_string(cls, config_str: str) -> NotificationConfig:
        """Parse notification config from string format."""
        parts = config_str.split(":", 1)
        if len(parts) != 2:
            raise ValueError("Invalid notification config format")
        
        notif_type, target = parts
        if notif_type not in NOTIFICATION_TYPES:
            raise ValueError(f"Invalid notification type: {notif_type}")

        config = cls(
            type=cast(NotificationType, notif_type),
            target=target.strip(),
        )
        validate_notification_config(config)
        return config


@dataclass
class Notification:
    """A notification message."""
    
    subject: str
    job: str
    status: NotificationStatus
    message: str
    details: Optional[str] = None
    hostname: str = field(default_factory=_default_hostname)
    data: Optional[JSONDict] = None
    event_type: Optional[str] = None
    state: Optional[NotificationState] = None
    dedup_key: Optional[str] = None
    actions: Optional[list[str]] = None
    delivery_policy: NotificationDeliveryPolicy = "always"
    event_id: str = field(default_factory=_default_event_id)
    occurred_at: str = field(default_factory=_default_occurred_at)

    def __post_init__(self) -> None:
        """Fill the common event fields used by every notification target."""
        if self.event_type is None:
            self.event_type = self.job
        if self.state is None:
            self.state = "success" if self.status in ("good", "info") else "firing"
        if not isinstance(self.event_id, str) or not _EVENT_ID_PATTERN.fullmatch(
            self.event_id
        ):
            raise ValueError("Notification event ID is invalid")
        if not isinstance(self.occurred_at, str) or len(self.occurred_at) > 64:
            raise ValueError("Notification occurrence time is invalid")
        from datetime import datetime

        try:
            occurred_time = datetime.fromisoformat(self.occurred_at)
        except ValueError as exc:
            raise ValueError("Notification occurrence time is invalid") from exc
        if occurred_time.tzinfo is None or occurred_time.utcoffset() is None:
            raise ValueError("Notification occurrence time is invalid")

    def to_dict(self) -> JSONDict:
        """Return a descriptive REST payload with separate event and operator data."""
        return {
            "schema_version": NOTIFICATION_SCHEMA_VERSION,
            "event": {
                "id": self.event_id,
                "occurred_at": self.occurred_at,
                "type": self.event_type,
                "state": self.state,
                "status": self.status,
                "deduplication_key": self.dedup_key,
            },
            "operator": {
                "subject": self.subject,
                "job": self.job,
                "system": self.hostname,
                "what_happened": self.message,
                "suggested_actions": list(self.actions or []),
                "details": self.details or "",
            },
            "data": self.data or {},
        }


class NotificationSender:
    """Handles sending notifications to configured targets."""
    
    def __init__(
        self, configs: list[NotificationConfig], logger: Optional[Logger] = None, *,
        webhook_failures: set[WebhookFailure] | None = None,
        replay: bool = False, test: bool = False,
    ):
        """Initialize notification sender.
        
        Args:
            configs: List of notification configurations
            logger: Optional logger for debugging
            webhook_failures: Optional set populated with sanitized failure categories
        """
        self.configs = configs
        self.logger = logger
        self.webhook_failures = webhook_failures
        self.replay = replay
        self.test = test
    
    def send(self, notification: Notification) -> bool:
        """Send notification to all configured targets.
        
        Returns:
            True only if ALL configured targets were sent successfully.
            Returns True if no targets are configured (nothing to fail).
        """
        if not self.configs:
            return True

        from lib import notification_delivery as delivery

        try:
            rules = delivery.routes()
        except (OSError, RuntimeError, ValueError):
            if self.logger:
                _log_event(self.logger, "Notification filters unavailable, skipping delivery", level=ERROR)
            return False
        try:
            saved = {delivery.key(item) for item in delivery.saved_targets()}
        except (OSError, RuntimeError, ValueError):
            saved = set()
        all_succeeded = True
        eligible_count = 0
        suppressed_levels: set[NotificationLevel] = set()
        for config in self.configs:
            tracked = False
            category = None
            retryable = False
            try:
                validate_notification_config(config)
                if not self.test and not delivery.allowed(rules, config, notification.event_type or notification.job):
                    continue
                if not self.test and not _should_deliver(notification, config.level):
                    # Check trust and reachability before the first alert.
                    if (notification.job == "setup" and config.level != "off"
                            and (config.has_panel_pin or config.auto_enroll)):
                        _probe_pinned_webhook(config.target, automatic=config.auto_enroll)
                    suppressed_levels.add(config.level)
                    continue
                eligible_count += 1
                tracked = self.replay or self.test or delivery.key(config) in saved
                outgoing = notification
                if tracked:
                    try:
                        outgoing = delivery.with_recovery(config, notification)
                    except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError):
                        if self.logger:
                            _log_event(self.logger, "Notification history unavailable", level=WARNING)
                if config.type in ("webhook", "web-panel"):
                    self._send_webhook(
                        config.target,
                        outgoing,
                        strict_https=config.strict_https,
                        ca_file=config.ca_file,
                        automatic=config.auto_enroll,
                        replay=self.replay,
                    )
                elif config.type == "mailbox":
                    self._send_mailbox(config.target, notification)
            except Exception as e:
                all_succeeded = False
                category = _classify_webhook_failure(e)
                if config.type in ("webhook", "web-panel"):
                    import urllib.error

                    cause = e.__cause__ or e
                    retryable = category == WebhookFailure.CONNECTION or (
                        isinstance(cause, urllib.error.HTTPError) and cause.code in _WEBHOOK_RETRYABLE_STATUS_CODES
                    )
                    if config.implicit_tls and category == WebhookFailure.CERTIFICATE:
                        category = WebhookFailure.CERTIFICATE_WARNING
                    if self.webhook_failures is not None:
                        self.webhook_failures.add(category)
                if self.logger:
                    _log_event(
                        self.logger,
                        "Notification delivery failed",
                        level=WARNING if category == WebhookFailure.CERTIFICATE_WARNING else ERROR,
                        job=notification.job,
                        notification_type=config.type,
                        target=_redact_notification_target(config),
                        error=(webhook_failure_guidance([category]) if category in {
                            WebhookFailure.CERTIFICATE, WebhookFailure.CERTIFICATE_WARNING,
                        } else str(e)),
                    )
            if tracked:
                try:
                    delivery.record(config, notification, category, retryable=retryable, replay=self.replay)
                except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
                    if self.logger:
                        _log_event(self.logger, "Could not save notification outcome or retry", level=WARNING)

        if eligible_count == 0 and suppressed_levels and self.logger:
            _log_event(
                self.logger,
                "Notification suppressed by notification level",
                level=DEBUG,
                job=notification.job,
                event_type=notification.event_type,
                status=notification.status,
                state=notification.state,
                notification_levels=",".join(sorted(suppressed_levels)),
            )
        
        return all_succeeded
    
    def _send_webhook(
        self,
        url: str,
        notification: Notification,
        *,
        strict_https: bool | None = None,
        ca_file: str | None = None,
        automatic: bool = False,
        replay: bool = False,
    ) -> None:
        """Send webhook notification via HTTP POST."""
        import json
        import urllib.error
        import urllib.request

        ssl_mod = _lazy("ssl")
        request_url, bearer_token, digest = _webhook_request_target(url)
        panel_tls = _panel_context_for_target(
            request_url, digest, enroll=(notification.job == "setup" or self.test) and not replay, automatic=automatic,
        )
        data = json.dumps(notification.to_dict()).encode('utf-8')
        headers = {
            'Content-Type': 'application/json',
            'User-Agent': 'basaltwater-notification/1.0',
            'X-Basaltwater-Event-ID': notification.event_id,
        }
        if bearer_token is not None:
            headers['Authorization'] = f'Bearer {bearer_token}'

        attempts = 1 if replay else len(_WEBHOOK_RETRY_DELAYS_SECONDS) + 1
        for attempt in range(attempts):
            request = urllib.request.Request(
                request_url,
                data=data,
                headers=headers,
                method='POST',
            )
            try:
                with _open_webhook_request(
                    request,
                    strict_https=strict_https,
                    ca_file=ca_file,
                    panel_tls=panel_tls,
                ) as response:
                    status = int(response.status)
                    if not 200 <= status < 300:
                        raise urllib.error.HTTPError(
                            request_url,
                            status,
                            f"HTTP {status}",
                            getattr(response, "headers", None),
                            response,
                        )
                if self.logger:
                    _log_event(
                        self.logger,
                        "Webhook notification sent",
                        level=INFO,
                        job=notification.job,
                        status=notification.status,
                        target=_redact_notification_target(
                            NotificationConfig(type="webhook", target=url)
                        ),
                        attempts=attempt + 1,
                    )
                return
            except urllib.error.HTTPError as exc:
                exc.close()
                if (
                    exc.code not in _WEBHOOK_RETRYABLE_STATUS_CODES
                    or attempt == attempts - 1
                ):
                    raise RuntimeError(
                        f"Webhook returned HTTP {exc.code}"
                    ) from exc
                failure = f"HTTP {exc.code}"
                delay = _webhook_retry_delay(exc, attempt)
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                reason = getattr(exc, "reason", exc)
                if (
                    isinstance(reason, ssl_mod.SSLError)
                    or attempt == attempts - 1
                ):
                    raise RuntimeError(
                        "Webhook connection failed: "
                        + _webhook_connection_error(reason)
                    ) from exc
                failure = _webhook_connection_error(reason)
                delay = _WEBHOOK_RETRY_DELAYS_SECONDS[attempt]

            if self.logger:
                _log_event(
                    self.logger,
                    "Webhook notification retry scheduled",
                    level=WARNING,
                    job=notification.job,
                    target=_redact_notification_target(
                        NotificationConfig(type="webhook", target=url)
                    ),
                    failed_attempt=attempt + 1,
                    reason=failure,
                    delay_seconds=delay,
                )
            time.sleep(delay)
    
    def _send_mailbox(self, email: str, notification: Notification) -> None:
        """Send email notification."""
        import json
        import subprocess

        body_parts = [
            f"[{notification.status.upper()}] {notification.subject}",
            f"Job: {notification.job}",
            f"Status: {notification.status.upper()}",
            f"System: {notification.hostname}",
            f"Event: {notification.event_type}",
            f"State: {notification.state}",
            f"Event ID: {notification.event_id}",
            f"Occurred: {notification.occurred_at}",
            "",
            "What happened:",
            notification.message,
        ]
        if notification.actions:
            body_parts.extend([
                "",
                "Suggested action:",
                *[f"- {action}" for action in notification.actions],
            ])
        if notification.details:
            body_parts.extend(["", "Details:", notification.details])
        if notification.dedup_key:
            body_parts.extend(["", f"Deduplication key: {notification.dedup_key}"])
        if notification.data:
            body_parts.extend([
                "",
                "Machine-readable event data (JSON):",
                json.dumps(notification.data, indent=2, sort_keys=True),
            ])
        body_parts.extend([
            "",
            "---",
            "This is an automated notification from basaltwater.",
            "Check system logs for detailed information.",
            "",
        ])
        body = "\n".join(body_parts)
        
        try:
            subprocess.run(
                ['mail', '-s', notification.subject, email],
                input=body.encode('utf-8'),
                check=True,
                capture_output=True,
                timeout=NETWORK_TIMEOUT_SECONDS
            )
            if self.logger:
                _log_event(
                    self.logger,
                    "Mailbox notification sent",
                    level=INFO,
                    job=notification.job,
                    status=notification.status,
                    target=_redact_notification_target(
                        NotificationConfig(type="mailbox", target=email)
                    ),
                )
                    
        except (FileNotFoundError, subprocess.CalledProcessError) as e:
            raise Exception(f"Failed to send email: {e}")


def send_notification(
    configs: list[NotificationConfig],
    subject: str,
    job: str,
    status: NotificationStatus,
    message: str,
    details: Optional[str] = None,
    logger: Optional[Logger] = None,
    data: Optional[JSONDict] = None,
    event_type: Optional[str] = None,
    state: Optional[NotificationState] = None,
    dedup_key: Optional[str] = None,
    actions: Optional[list[str]] = None,
    delivery_policy: NotificationDeliveryPolicy = "always",
    *,
    webhook_failures: set[WebhookFailure] | None = None,
) -> bool:
    """Send a notification to configured targets."""
    notification = Notification(
        subject=subject,
        job=job,
        status=status,
        message=message,
        details=details,
        data=data,
        event_type=event_type,
        state=state,
        dedup_key=dedup_key,
        actions=actions,
        delivery_policy=delivery_policy,
    )
    
    sender = NotificationSender(configs, logger=logger, webhook_failures=webhook_failures)
    return sender.send(notification)


def send_notification_safe(
    configs: list[NotificationConfig],
    subject: str,
    job: str,
    status: NotificationStatus,
    message: str,
    details: Optional[str] = None,
    logger: Optional[Logger] = None,
    data: Optional[JSONDict] = None,
    event_type: Optional[str] = None,
    state: Optional[NotificationState] = None,
    dedup_key: Optional[str] = None,
    actions: Optional[list[str]] = None,
    delivery_policy: NotificationDeliveryPolicy = "always",
) -> bool:
    """Send a notification and suppress delivery errors."""
    if not configs:
        return True
    try:
        notification_kwargs: dict[str, object] = {
            "subject": subject,
            "job": job,
            "status": status,
            "message": message,
            "details": details,
            "logger": logger,
            "event_type": event_type,
            "state": state,
            "dedup_key": dedup_key,
            "actions": actions,
            "delivery_policy": delivery_policy,
        }
        if data is not None:
            notification_kwargs["data"] = data
        delivered = send_notification(configs, **notification_kwargs)  # type: ignore[arg-type]
        if delivered is False and logger:
            _log_event(
                logger,
                "Notification delivery incomplete",
                level=WARNING,
                job=job,
            )
        return delivered
    except Exception as e:
        if logger:
            _log_event(
                logger,
                "Notification send suppressed after delivery failure",
                level=WARNING,
                job=job,
                error=str(e),
            )
        return False


def parse_notification_args(
    notify_args: Optional[list[list[str]]],
    notification_level: object = None,
    strict_https: object = None,
    ca_file: object = None,
) -> list[NotificationConfig]:
    """Parse notification arguments from command line."""
    if not notify_args:
        return []

    level = normalize_notification_level(notification_level)
    strict_tls = normalize_notification_strict_https(strict_https, ca_file)
    ca_file = normalize_notification_ca_file(ca_file, strict_tls)
    
    configs: list[NotificationConfig] = []
    seen: set[tuple[str, str]] = set()
    for notify_arg in notify_args:
        if not isinstance(notify_arg, (list, tuple)) or len(notify_arg) != 2:
            continue
        
        notif_type, target = notify_arg
        if notif_type not in NOTIFICATION_TYPES or not isinstance(target, str):
            continue
        config = NotificationConfig(
            type=cast(NotificationType, notif_type),
            target=target.strip(),
            level=level,
            strict_https=None if strict_https is None else strict_tls,
            ca_file=ca_file,
        )
        try:
            validate_notification_config(config)
        except ValueError:
            continue
        identity = (config.type, config.target)
        if identity in seen:
            continue
        seen.add(identity)
        configs.append(config)
    
    return configs


def validate_notification_config(config: NotificationConfig) -> None:
    """Validate a parsed notification target."""

    if (
        not isinstance(config.type, str)
        or config.type not in NOTIFICATION_TYPES
        or not isinstance(config.target, str)
    ):
        raise ValueError("Invalid notification configuration")
    normalize_notification_level(config.level)
    normalize_notification_ca_file(
        config.ca_file, normalize_notification_strict_https(config.strict_https, config.ca_file),
    )
    target = config.target.strip()
    if not target:
        raise ValueError(f"Notification target for {config.type} must not be empty")

    if config.type in ("webhook", "web-panel"):
        if config.type == "web-panel":
            if not is_panel_link(target):
                raise ValueError("Invalid web panel link")
            return
        try:
            _webhook_request_target(target)
        except ValueError:
            raise ValueError("Invalid webhook URL")
        return

    if config.type == "mailbox":
        if target.startswith("-") or not _MAILBOX_PATTERN.fullmatch(target):
            raise ValueError("Invalid mailbox address")
        return

    raise ValueError(f"Invalid notification type: {config.type}")


def _webhook_request_target(target: str) -> tuple[str, str | None, str | None]:
    """Separate the wire URL, bearer token and optional panel CA digest."""

    if (
        not isinstance(target, str)
        or len(target) > 4096
        or any(ord(character) <= 32 or ord(character) == 127 for character in target)
    ):
        raise ValueError("Webhook URL is too long")
    import urllib.parse

    try:
        parsed = urllib.parse.urlsplit(target)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Webhook URL is malformed") from exc
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise ValueError("Webhook URL is malformed")
    token, digest = _lazy("split_panel_fragment")(parsed.fragment)
    if digest is not None:
        if not token or parsed.scheme != "https":
            raise ValueError("Panel trust requires an HTTPS bearer target")
        if parsed.fragment.endswith(_lazy("LAN_SUFFIX")):
            _lazy("validate_lan_panel")(target)
        else:
            _lazy("validate_panel_pin")(parsed.hostname, digest)
    bearer_token = token or None
    if bearer_token is not None:
        if parsed.scheme != "https" or not _BEARER_TOKEN_PATTERN.fullmatch(
            bearer_token
        ):
            raise ValueError("Webhook bearer token is invalid")
    return parsed._replace(fragment="").geturl(), bearer_token, digest or None


def is_panel_link(target: str) -> bool:
    """Recognize only canonical HTTPS ingest links with a valid bearer token."""
    if "#" not in target or "?" in target:
        return False
    from common.web_panel_events import WEB_PANEL_NOTIFICATION_ENDPOINT

    try:
        url, token, _ = _webhook_request_target(target)
    except ValueError:
        return False
    import urllib.parse

    return bool(token and urllib.parse.urlsplit(url).path == WEB_PANEL_NOTIFICATION_ENDPOINT)


def _panel_context_for_target(
    request_url: str, digest: str | None, *, enroll: bool = False, automatic: bool = False,
) -> ssl.SSLContext | None:
    if automatic and not digest:
        return _lazy("lan_panel_context")(request_url, enroll=enroll, automatic=True)
    if not digest:
        return None
    if digest == _lazy("LAN_FIRST_USE"):
        return _lazy("lan_panel_context")(request_url, enroll=enroll)
    import urllib.parse

    host = urllib.parse.urlsplit(request_url).hostname
    assert host is not None
    return _lazy("panel_context")(host, digest)


def validate_notification_args(notify_args: Optional[list[list[str]]]) -> None:
    """Validate raw --notify argument pairs from CLI/config surfaces."""

    if not notify_args:
        return
    if not isinstance(notify_args, list):
        raise ValueError("--notify configuration must be a list")

    for notify_arg in notify_args:
        if not isinstance(notify_arg, (list, tuple)) or len(notify_arg) != 2:
            raise ValueError(
                "--notify requires TYPE and TARGET"
            )
        notif_type, target = notify_arg
        if (
            not isinstance(notif_type, str)
            or notif_type not in NOTIFICATION_TYPES
        ):
            raise ValueError(f"Invalid notification type: {notif_type}")
        if not isinstance(target, str):
            raise ValueError(f"Notification target for {notif_type} must be text")
        validate_notification_config(
            NotificationConfig(type=cast(NotificationType, notif_type), target=target)
        )


def normalize_notification_level(value: object) -> NotificationLevel:
    """Return a validated notification level, applying the default when omitted."""

    if value is None:
        return DEFAULT_NOTIFICATION_LEVEL
    if not isinstance(value, str) or value not in NOTIFICATION_LEVELS:
        raise ValueError(
            "Notification level must be one of: "
            + ", ".join(NOTIFICATION_LEVELS)
        )
    return cast(NotificationLevel, value)


def notification_level_from_state(
    value: object,
    logger: Optional[Logger] = None,
) -> NotificationLevel:
    """Load a saved level without letting corrupt state disable notifications."""

    try:
        return normalize_notification_level(value)
    except ValueError as exc:
        if logger:
            _log_event(
                logger,
                "Invalid saved notification level; using default",
                level=WARNING,
                error=str(exc),
                notification_level=DEFAULT_NOTIFICATION_LEVEL,
            )
        return DEFAULT_NOTIFICATION_LEVEL


def normalize_notification_strict_https(value: object, ca_file: object = None) -> bool:
    """Return whether HTTPS notification webhooks must verify certificates."""

    if value is None:
        return True
    if not isinstance(value, bool):
        raise ValueError("Strict notification HTTPS setting must be boolean")
    if not value and ca_file not in (None, ""):
        raise ValueError("Notification CA files require verified HTTPS")
    return value


def normalize_notification_ca_file(value: object, strict_https: bool) -> str | None:
    """Validate a sender-local PEM path without requiring it on the controller."""
    if value is None or value == "":
        return None
    if not strict_https:
        raise ValueError("Notification CA files require verified HTTPS")
    if not isinstance(value, str) or not os.path.isabs(value):
        raise ValueError("Notification CA file must be an absolute path on the sender")
    from lib.validation import validate_filesystem_path

    validate_filesystem_path(value)
    return value


def notification_strict_https_from_state(state: JSONDict) -> bool | None:
    """Read the saved setting, including the legacy implicit false value."""
    value = state.get("notification_strict_https")
    if value is False and state.get("notification_allow_unverified_https") is not True:
        return None
    if value is None or isinstance(value, bool):
        return value
    return True  # Preserve verification for malformed saved policy.


def load_notification_configs_from_state(logger: Optional[Logger] = None) -> list[NotificationConfig]:
    """Load notification configs from saved machine state.
    
    This helper loads notification configurations that were previously saved during
    setup, allowing service tools to use the same notification targets without
    re-parsing command-line arguments.
    
    Args:
        logger: Optional logger for debugging
    
    Returns:
        List of NotificationConfig objects, empty list if state not found or parsing fails
    
    Example:
        # In a service tool (e.g., auto_update_node.py)
        configs = load_notification_configs_from_state(logger)
        sender = NotificationSender(configs, logger=logger)
    """
    try:
        from lib.machine_state import load_notification_state
        return notification_configs_from_state(load_notification_state(), logger)
    except (ImportError, OSError, ValueError) as exc:
        if logger:
            _log_event(logger, "Failed to load notification configs from machine state",
                      level=WARNING, error=str(exc))
        return []


def notification_configs_from_state(
    setup_config: JSONDict | None, logger: Optional[Logger] = None,
) -> list[NotificationConfig]:
    """Parse saved sender policy for services and standalone storage jobs."""
    try:
        if setup_config and 'notify_specs' in setup_config:
            notify_specs = setup_config['notify_specs']
            if not isinstance(notify_specs, list):
                raise ValueError("Saved notification targets must be a list")
            notification_level = notification_level_from_state(
                setup_config.get("notification_level"),
                logger,
            )
            strict_https = notification_strict_https_from_state(setup_config)
            configs: list[NotificationConfig] = []
            seen: set[tuple[str, str]] = set()
            invalid_count = 0
            for notify_spec in notify_specs:
                parsed = parse_notification_args(
                    [notify_spec],
                    notification_level=notification_level,
                    strict_https=strict_https,
                    ca_file=setup_config.get("notification_ca_file"),
                )
                if not parsed:
                    invalid_count += 1
                    continue
                config = parsed[0]
                identity = (config.type, config.target)
                if identity not in seen:
                    seen.add(identity)
                    configs.append(config)
            if invalid_count and logger:
                _log_event(
                    logger,
                    "Failed to load notification configs from machine state",
                    level=WARNING,
                    error=f"Ignored {invalid_count} invalid target(s)",
                )
            return configs
    except (ImportError, OSError, ValueError, KeyError, TypeError) as e:
        if logger:
            _log_event(
                logger,
                "Failed to load notification configs from machine state",
                level=WARNING,
                error=str(e),
            )
    
    return []


def send_setup_notification(
    notify_specs: Optional[list[list[str]]],
    system_type: str,
    host: str,
    success: bool,
    errors: Optional[list[str]] = None,
    friendly_name: Optional[str] = None,
    logger: Optional[Logger] = None,
    notification_level: object = None,
    strict_https: object = None,
    ca_file: object = None,
    *,
    webhook_failures: set[WebhookFailure] | None = None,
    event_type: str = "setup",
) -> bool:
    """Send a notification summarizing setup results.

    Args:
        notify_specs: Raw notify specs from SetupConfig (list of [type, target] pairs)
        system_type: The system type that was set up
        host: The host that was set up
        success: Whether setup completed successfully
        errors: Optional list of error messages encountered during setup
        friendly_name: Optional human-readable name for this system
        logger: Optional logger for debugging
        notification_level: Delivery threshold for this system
        strict_https: Require certificate and hostname verification for HTTPS
            webhook targets
        ca_file: Optional additional PEM trust bundle on the sender
        webhook_failures: Optional set populated with sanitized failure categories

    Returns:
        True if all notifications were sent successfully, False otherwise
    """
    configs = parse_notification_args(
        notify_specs,
        notification_level=notification_level,
        strict_https=strict_https,
        ca_file=ca_file,
    )
    if not configs:
        return True

    # Build a descriptive identifier: prefer friendly_name, fall back to host
    identifier = f"{friendly_name} ({host})" if friendly_name else host

    if success:
        status: NotificationStatus = "good"
        subject = f"Setup complete: {system_type} on {identifier}"
        message = f"Setup of {system_type} on {identifier} completed successfully."
    else:
        status = "error"
        subject = f"Setup failed: {system_type} on {identifier}"
        message = f"Setup of {system_type} on {identifier} failed."
        if event_type == "maintenance.cachyos.update":
            subject = f"CachyOS update failed on {identifier}"
            message = "The workstation package upgrade failed. Check the local pacman output before retrying setup."

    details_parts = [f"System type: {system_type}", f"Host: {host}"]
    if friendly_name:
        details_parts.append(f"Name: {friendly_name}")
    if errors:
        details_parts.append(f"\nErrors ({len(errors)}):")
        for error in errors:
            details_parts.append(f"  - {error}")
    details = "\n".join(details_parts)

    return send_notification(
        configs,
        subject=subject,
        job="setup",
        status=status,
        message=message,
        details=details,
        logger=logger,
        event_type=event_type,
        state="success" if success else "firing",
        dedup_key=f"setup:{system_type}:{host}",
        webhook_failures=webhook_failures,
    )


def _should_deliver(
    notification: Notification,
    notification_level: object = None,
) -> bool:
    """Return whether an event passes the system's outbound notification level."""

    level = normalize_notification_level(notification_level)
    if level == "off":
        return False
    if level == "verbose":
        return True
    if level == "error":
        return notification.status == "error" or notification.state == "resolved"
    if level == "warning":
        return notification.status in ("warning", "error") or notification.state in (
            "firing",
            "resolved",
        )
    if notification.delivery_policy == "always":
        return True
    return notification.status in ("warning", "error") or notification.state in (
        "firing",
        "resolved",
    )


def _redact_notification_target(config: NotificationConfig) -> str:
    """Return a log-safe summary of a notification target."""

    return notification_target_summary(config.type, config.target)


def notification_target_summary(notification_type: str, target: str) -> str:
    """Return a display-safe target without endpoint paths or credentials."""

    if notification_type in ("webhook", "web-panel"):
        import urllib.parse

        try:
            request_url, _, _ = _webhook_request_target(target)
            parsed = urllib.parse.urlsplit(request_url)
            port = parsed.port
        except (TypeError, ValueError):
            return "unknown webhook"
        if not parsed.hostname:
            return "unknown webhook"
        host = (
            f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
        )
        port_suffix = f":{port}" if port is not None else ""
        scheme = parsed.scheme if parsed.scheme in {"http", "https"} else "webhook"
        return f"{scheme}://{host}{port_suffix}"

    if (
        notification_type == "mailbox"
        and isinstance(target, str)
        and not target.startswith("-")
        and _MAILBOX_PATTERN.fullmatch(target)
    ):
        _local_part, domain = target.rsplit("@", 1)
        return f"*@{domain}"

    if notification_type == "mailbox":
        return "unknown mailbox"
    return "unknown notification target"


def _open_webhook_request(
    request: urllib.request.Request,
    *,
    strict_https: bool | None = None,
    ca_file: str | None = None,
    panel_tls: ssl.SSLContext | None = None,
) -> Any:
    import urllib.request

    handlers: list[Any] = [_lazy("_RejectWebhookRedirects")()]
    if request.type == "https":
        handlers.append(
            urllib.request.HTTPSHandler(
                context=panel_tls or _webhook_ssl_context(strict_https, ca_file),
            )
        )
    opener = urllib.request.build_opener(*handlers)
    return opener.open(request, timeout=NETWORK_TIMEOUT_SECONDS)


def _probe_pinned_webhook(target: str, *, automatic: bool = False) -> None:
    """Verify the pinned HTTPS origin without sending notification data."""
    import http.client
    import urllib.error
    import urllib.parse
    import urllib.request

    request_url, _, digest = _webhook_request_target(target)
    context = _panel_context_for_target(request_url, digest, enroll=True, automatic=automatic)
    parsed = urllib.parse.urlsplit(request_url)
    origin = parsed._replace(path="/", query="").geturl()
    request = urllib.request.Request(origin, method="HEAD")
    try:
        _open_webhook_request(request, panel_tls=context).close()
    except urllib.error.HTTPError as exc:
        # Any response from the verified listener confirms TLS. The panel
        # may require authentication or redirect from its root page.
        exc.close()
    except (OSError, http.client.HTTPException) as exc:
        raise RuntimeError("Could not verify the panel HTTPS listener") from exc


def _webhook_ssl_context(strict_https: bool | None = None, ca_file: str | None = None) -> ssl.SSLContext:
    """Return the configured TLS policy for an HTTPS webhook."""
    ssl_mod = _lazy("ssl")

    if normalize_notification_strict_https(strict_https, ca_file):
        context = ssl_mod.create_default_context()
        if ca_file:
            try:
                context.load_verify_locations(cafile=ca_file)
            except (OSError, ValueError) as exc:
                raise _WebhookCAError("Could not load the notification CA file on the sender") from exc
        return context
    context = ssl_mod.SSLContext(ssl_mod.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl_mod.CERT_NONE
    return context


def _webhook_retry_delay(exc: urllib.error.HTTPError, attempt: int) -> float:
    retry_after = exc.headers.get("Retry-After") if exc.headers else None
    if isinstance(retry_after, str) and retry_after.isdigit():
        return float(min(int(retry_after), _MAX_RETRY_AFTER_SECONDS))
    return _WEBHOOK_RETRY_DELAYS_SECONDS[attempt]


def _webhook_connection_error(reason: object) -> str:
    if isinstance(reason, OSError) and reason.strerror:
        return f"{type(reason).__name__}: {reason.strerror}"
    return type(reason).__name__
