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
from typing import TYPE_CHECKING, Any, Literal, Optional, cast

from lib.lazy_imports import lazy_names
from lib.types import JSONDict

if TYPE_CHECKING:
    from logging import Logger
    import ssl
    import urllib.error
    import urllib.request
    from lib.notification_trust import PanelTrustError, SelfSignedTrustError, panel_context

_load_name, _lazy = lazy_names(globals(), {
    "ssl": ("ssl", None),
    "LAN_FIRST_USE": ("lib.notification_trust", "LAN_FIRST_USE"),
    "LAN_SUFFIX": ("lib.notification_trust", "LAN_SUFFIX"),
    "PanelTrustError": ("lib.notification_trust", "PanelTrustError"),
    "SELF_SIGNED_VERIFY_CODES": ("lib.notification_trust", "SELF_SIGNED_VERIFY_CODES"),
    "SelfSignedTrustError": ("lib.notification_trust", "SelfSignedTrustError"),
    "describe_cert_verification_error": ("lib.notification_trust", "describe_cert_verification_error"),
    "has_saved_lan_pin": ("lib.notification_trust", "has_saved_lan_pin"),
    "lan_panel_context": ("lib.notification_trust", "lan_panel_context"),
    "panel_context": ("lib.notification_trust", "panel_context"),
    "split_panel_fragment": ("lib.notification_trust", "split_panel_fragment"),
    "validate_lan_panel": ("lib.notification_trust", "validate_lan_panel"),
    "validate_panel_pin": ("lib.notification_trust", "validate_panel_pin"),
    "verify_self_signed_context": ("lib.notification_trust", "verify_self_signed_context"),
})
DEBUG = 10
INFO = 20
WARNING = 30
ERROR = 40


def _reject_webhook_redirects() -> type[Any]:
    handler = globals().get("_RejectWebhookRedirects")
    if handler is not None:
        return handler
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

    globals()["_RejectWebhookRedirects"] = _RejectWebhookRedirects
    return _RejectWebhookRedirects


def __getattr__(name: str) -> Any:
    if name == "_RejectWebhookRedirects":
        return _reject_webhook_redirects()
    return _load_name(name)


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
    WebhookFailure.PANEL_CA: "Panel CA enrollment failed. Check port 8442, the receiver certificate and saved CA trust, or run 'basaltw notify test --probe-only'.",
    WebhookFailure.CA_FILE: "The sender could not load the configured CA file. Check --notification-ca-file.",
    WebhookFailure.CERTIFICATE: "HTTPS certificate verification failed. Check the receiver certificate expiry, hostname/IP SAN, and issuer CA with 'basaltw notify test --probe-only'. "
    "Valid self-signed certificates are trusted by default unless strict verification, --notification-ca-file, or a panel pin is configured. "
    "For a private CA, verify it independently and supply its PEM with --notification-ca-file. "
    "For a Basaltwater panel, use its full link with the CA hash or choose --notify lan-panel - on a trusted LAN.",
    WebhookFailure.TLS: "The HTTPS handshake failed. Verify the URL scheme (http:// vs https://), port, and that the receiver supports TLS 1.2 or newer.",
    WebhookFailure.HTTP: "The receiver returned an unsuccessful HTTP status. Check the endpoint path, receiver status, and bearer token.",
    WebhookFailure.CONNECTION: "The connection failed. Check DNS, routing, firewall rules, and receiver availability.",
    WebhookFailure.UNKNOWN: "Delivery failed for an unexpected reason. Check receiver connectivity, run 'basaltw notify test', and inspect local logs.",
}


@dataclass(frozen=True)
class DeliveryIssue:
    """Secret-safe per-target failure or warning for setup output and CLI tools."""

    target: str
    category: WebhookFailure
    summary: str
    guidance: str
    warning: bool = False


def format_delivery_issue(issue: DeliveryIssue, *, include_target: bool = True) -> str:
    """Format one DeliveryIssue concisely without trailing duplicate punctuation."""
    summary = issue.summary.rstrip(".")
    guidance = issue.guidance.strip()
    body = f"{summary}. {guidance}" if guidance else f"{summary}."
    return f"{issue.target}: {body}" if include_target else body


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
    import http.client
    import urllib.error

    ssl_mod = _lazy("ssl")
    if isinstance(error, _lazy("SelfSignedTrustError")):
        cause = error.__cause__
        if isinstance(cause, ssl_mod.SSLCertVerificationError) or error.verify_code is not None:
            return WebhookFailure.CERTIFICATE
        if isinstance(cause, ssl_mod.SSLError):
            return WebhookFailure.TLS
        if isinstance(cause, OSError):
            return WebhookFailure.CONNECTION
        return WebhookFailure.CERTIFICATE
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
    if isinstance(cause, (OSError, http.client.HTTPException)) or isinstance(reason, (OSError, http.client.HTTPException)):
        return WebhookFailure.CONNECTION
    return WebhookFailure.UNKNOWN


def _http_status_label(code: int) -> str:
    import http

    try:
        phrase = http.HTTPStatus(code).phrase
    except ValueError:
        return f"HTTP {code}"
    return f"HTTP {code} ({phrase})"


def _http_status_guidance(code: int, *, is_panel: bool) -> str:
    if code in (401, 403):
        if is_panel:
            return "The panel rejected the bearer token. Confirm the sender link and update it with --notify webhook - or 'basaltw notify replace'."
        return "The receiver rejected authentication. Verify the webhook token/secret and update the target with --notify webhook - or 'basaltw notify replace'."
    if code in (404, 405):
        if is_panel:
            return "The panel ingest endpoint was not found or rejected POST. Confirm --web-panel-notification-ingest is enabled on the panel host."
        return "The webhook endpoint was not found or rejected POST. Verify the receiver URL path and confirm the webhook receiver is enabled."
    if code in (301, 302, 303, 307, 308):
        return "The receiver returned an HTTP redirect (redirects are refused to protect credentials). Update --notify to the final URL."
    if code == 413:
        return "The receiver rejected the request body size. Check reverse-proxy upload limits (such as client_max_body_size)."
    if code == 429:
        return "The receiver rate-limited delivery. Wait and retry with 'basaltw notify flush --force'."
    if 500 <= code <= 599:
        return "The receiver returned a server error after retries. Check the receiver service status and logs."
    return "Verify the webhook URL path, receiver status, and authentication settings."


def _safe_ssl_reason(exc: ssl.SSLError) -> str:
    reason = getattr(exc, "reason", None)
    mapping = {
        "WRONG_VERSION_NUMBER": "wrong TLS version (receiver may be serving plain HTTP on this port)",
        "UNSUPPORTED_PROTOCOL": "unsupported TLS protocol version",
        "SSLV3_ALERT_HANDSHAKE_FAILURE": "TLS handshake rejected by receiver",
        "TLSV1_ALERT_PROTOCOL_VERSION": "receiver rejected TLS protocol version",
        "UNEXPECTED_EOF_WHILE_READING": "connection closed during TLS handshake",
    }
    if isinstance(reason, str):
        if reason in mapping:
            return mapping[reason]
        if re.fullmatch(r"[A-Z0-9_]{3,64}", reason):
            return reason.lower().replace("_", " ")
    return type(exc).__name__


def _describe_delivery_failure(
    config: NotificationConfig,
    error: Exception,
    category: WebhookFailure,
    *,
    enroll: bool = False,
) -> DeliveryIssue:
    """Build a secret-safe, actionable per-target failure diagnostic."""
    import http.client
    import socket
    import subprocess
    import urllib.error

    ssl_mod = _lazy("ssl")
    target = _redact_notification_target(config)

    if isinstance(error, _lazy("SelfSignedTrustError")):
        return DeliveryIssue(
            target=target,
            category=category,
            summary=str(error),
            guidance=error.guidance,
        )

    if isinstance(error, _lazy("PanelTrustError")):
        return DeliveryIssue(
            target=target,
            category=category,
            summary=str(error),
            guidance=error.guidance or _WEBHOOK_FAILURE_GUIDANCE[WebhookFailure.PANEL_CA],
        )

    if isinstance(error, _WebhookCAError):
        cause_detail = _webhook_connection_error(error.__cause__) if error.__cause__ else "read failed"
        return DeliveryIssue(
            target=target,
            category=category,
            summary=f"could not load --notification-ca-file ({cause_detail})",
            guidance="Verify the absolute PEM path exists on the sender, is readable, and contains valid PEM certificates.",
        )

    cause = error.__cause__ if isinstance(error, RuntimeError) and error.__cause__ is not None else error

    if config.type == "mailbox":
        if isinstance(cause, FileNotFoundError):
            return DeliveryIssue(
                target=target,
                category=category,
                summary="local 'mail' command is not installed",
                guidance="Install and configure a local mail transport agent (MTA) and mailutils on the sender.",
            )
        if isinstance(cause, subprocess.CalledProcessError):
            return DeliveryIssue(
                target=target,
                category=category,
                summary=f"local 'mail' command exited with status {cause.returncode}",
                guidance="Check the local MTA configuration and mail logs on the sender.",
            )
        return DeliveryIssue(
            target=target,
            category=category,
            summary=f"mailbox delivery failed ({type(cause).__name__})",
            guidance="Check the local MTA configuration and mail logs on the sender.",
        )

    if isinstance(cause, urllib.error.HTTPError):
        return DeliveryIssue(
            target=target,
            category=category,
            summary=f"receiver returned {_http_status_label(cause.code)}",
            guidance=_http_status_guidance(cause.code, is_panel=config.type == "web-panel"),
        )

    reason = cause.reason if isinstance(cause, urllib.error.URLError) else cause

    if isinstance(reason, ssl_mod.SSLCertVerificationError):
        verify_desc = _lazy("describe_cert_verification_error")(reason)
        verify_code = getattr(reason, "verify_code", None)
        pinned_panel = config.has_panel_pin or (
            config.auto_enroll and _lazy("has_saved_lan_pin")(config.target)
        )
        if pinned_panel:
            return DeliveryIssue(
                target=target,
                category=category,
                summary=f"certificate no longer matches the saved panel CA pin ({verify_desc})",
                guidance=(
                    "Inspect cached trust with 'basaltw notify trust list'. If the panel CA was rotated, "
                    "verify the new PEM SHA-256 on the panel host and run "
                    "'basaltw notify trust renew INDEX --sha256 HASH' or "
                    "'basaltw patch HOST USER --notification-panel-ca-sha256 PANEL_HOST HASH'."
                ),
            )
        if config.auto_enroll and not enroll and verify_code in {20, 21}:
            return DeliveryIssue(
                target=target,
                category=category,
                summary=f"LAN panel CA is not enrolled on this sender yet ({verify_desc})",
                guidance=(
                    "Rerun setup or run 'basaltw notify test' to enroll the panel CA on port 8442, "
                    "or supply its PEM with --notification-ca-file PATH."
                ),
            )
        if not config.implicit_tls:
            return DeliveryIssue(
                target=target,
                category=category,
                summary=f"strict HTTPS certificate verification failed ({verify_desc})",
                guidance=(
                    "Check certificate expiry, hostname/IP SAN, and issuer CA with 'basaltw notify test --probe-only'. "
                    "For a private CA, supply its PEM with --notification-ca-file PATH, or omit "
                    "--notification-strict-https to trust valid self-signed certificates."
                ),
            )
        return DeliveryIssue(
            target=target,
            category=category,
            summary=f"HTTPS certificate verification failed ({verify_desc})",
            guidance=(
                "Inspect the receiver certificate with 'basaltw notify test --probe-only'. "
                "For a private CA, supply its verified PEM with --notification-ca-file PATH; "
                "for a Basaltwater panel, use its full link with .ca-sha256=HASH or --notify lan-panel -; "
                "or pass --notification-allow-unverified-https to bypass certificate checks."
            ),
        )

    if isinstance(reason, ssl_mod.SSLError):
        return DeliveryIssue(
            target=target,
            category=category,
            summary=f"HTTPS TLS handshake failed ({_safe_ssl_reason(reason)})",
            guidance="Verify the URL scheme (http:// vs https://), port, and that the receiver supports TLS 1.2 or newer.",
        )

    if isinstance(reason, (OSError, http.client.HTTPException)) or isinstance(cause, (OSError, http.client.HTTPException)):
        err = reason if isinstance(reason, (OSError, http.client.HTTPException)) else cause
        detail = _webhook_connection_error(err)
        if isinstance(err, ConnectionRefusedError):
            guidance = "Verify the receiver service is running, listening on that port, and allowed by firewall rules."
        elif isinstance(err, TimeoutError):
            guidance = "Connection timed out. Verify network routing, firewall rules, and receiver availability from this host."
        elif isinstance(err, socket.gaierror):
            guidance = "DNS lookup failed. Verify the receiver hostname and DNS configuration on this sender."
        else:
            guidance = "Check network routing, firewall rules, and receiver availability, or run 'basaltw notify test'."
        return DeliveryIssue(
            target=target,
            category=category,
            summary=f"connection failed ({detail})",
            guidance=guidance,
        )

    return DeliveryIssue(
        target=target,
        category=category,
        summary=f"unexpected internal sender error ({type(error).__name__})",
        guidance="This indicates an internal Basaltwater error rather than a receiver or flag issue; update Basaltwater or inspect local logs.",
    )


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
        delivery_issues: list[DeliveryIssue] | None = None,
        replay: bool = False, test: bool = False,
    ):
        """Initialize notification sender.
        
        Args:
            configs: List of notification configurations
            logger: Optional logger for debugging
            webhook_failures: Optional set populated with sanitized failure categories
            delivery_issues: Optional list populated with secret-safe per-target
                failure diagnostics and non-blocking warnings
        """
        self.configs = configs
        self.logger = logger
        self.webhook_failures = webhook_failures
        self.delivery_issues = delivery_issues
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
        except (OSError, RuntimeError, ValueError) as exc:
            if self.delivery_issues is not None:
                self.delivery_issues.append(
                    DeliveryIssue(
                        target="notification routes",
                        category=WebhookFailure.UNKNOWN,
                        summary=f"notification filter configuration could not be read ({type(exc).__name__})",
                        guidance="Check permissions and syntax of /etc/basaltwater/notification-routes.json (or user notification-routes.json).",
                    )
                )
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
        enroll_allowed = (notification.job == "setup" or self.test) and not self.replay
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
                    if (enroll_allowed and config.level != "off" and config.type != "mailbox"
                            and config.target.lower().startswith("https://")
                            and (config.has_panel_pin or config.implicit_tls)):
                        _probe_setup_webhook(
                            config.target,
                            automatic=config.auto_enroll,
                            warnings_out=self.delivery_issues,
                            logger=self.logger,
                        )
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
                        implicit_tls=config.implicit_tls,
                        automatic=config.auto_enroll,
                        replay=self.replay,
                        warnings_out=self.delivery_issues,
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
                    pinned_lan = config.auto_enroll and _lazy("has_saved_lan_pin")(config.target)
                    if config.implicit_tls and not pinned_lan and category == WebhookFailure.CERTIFICATE:
                        category = WebhookFailure.CERTIFICATE_WARNING
                    if self.webhook_failures is not None:
                        self.webhook_failures.add(category)
                issue = _describe_delivery_failure(
                    config, e, category, enroll=enroll_allowed,
                )
                if self.delivery_issues is not None:
                    self.delivery_issues.append(issue)
                if self.logger:
                    _log_event(
                        self.logger,
                        "Notification delivery failed",
                        level=WARNING if category == WebhookFailure.CERTIFICATE_WARNING else ERROR,
                        job=notification.job,
                        notification_type=config.type,
                        target=issue.target,
                        error=format_delivery_issue(issue, include_target=False),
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
        implicit_tls: bool = False,
        automatic: bool = False,
        replay: bool = False,
        warnings_out: list[DeliveryIssue] | None = None,
    ) -> None:
        """Send webhook notification via HTTP POST."""
        import http.client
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

        max_attempts = 1 if replay else len(_WEBHOOK_RETRY_DELAYS_SECONDS) + 1
        attempt = 0
        active_tls = panel_tls
        self_signed_checked = False
        self_signed_result = None
        while attempt < max_attempts:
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
                    panel_tls=active_tls,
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
                target_summary = notification_target_summary("webhook", url)
                if self.logger:
                    extra: dict[str, Any] = {}
                    if self_signed_result is not None:
                        extra["trust"] = "self-signed"
                        extra["certificate_sha256"] = self_signed_result.fingerprint[:16]
                    _log_event(
                        self.logger,
                        "Webhook notification sent",
                        level=INFO,
                        job=notification.job,
                        status=notification.status,
                        target=target_summary,
                        attempts=attempt + 1,
                        **extra,
                    )
                return
            except urllib.error.HTTPError as exc:
                exc.close()
                if (
                    exc.code not in _WEBHOOK_RETRYABLE_STATUS_CODES
                    or attempt == max_attempts - 1
                ):
                    raise RuntimeError(
                        f"Webhook returned HTTP {exc.code}"
                    ) from exc
                failure = f"HTTP {exc.code}"
                delay = _webhook_retry_delay(exc, attempt)
                attempt += 1
            except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
                reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
                if (
                    implicit_tls
                    and active_tls is None
                    and request.type == "https"
                    and isinstance(reason, ssl_mod.SSLCertVerificationError)
                    and getattr(reason, "verify_code", None) in _lazy("SELF_SIGNED_VERIFY_CODES")
                    and not self_signed_checked
                ):
                    self_signed_checked = True
                    self_signed_result = _lazy("verify_self_signed_context")(request_url)
                    if self_signed_result.warnings:
                        target_summary = notification_target_summary("webhook", url)
                        for warning in self_signed_result.warnings:
                            issue = DeliveryIssue(
                                target=target_summary,
                                category=WebhookFailure.CERTIFICATE_WARNING,
                                summary=warning.summary,
                                guidance=warning.guidance,
                                warning=True,
                            )
                            if warnings_out is not None:
                                warnings_out.append(issue)
                            if self.logger:
                                _log_event(
                                    self.logger,
                                    "Self-signed webhook certificate warning",
                                    level=WARNING,
                                    job=notification.job,
                                    target=target_summary,
                                    warning=format_delivery_issue(issue, include_target=False),
                                )
                    active_tls = self_signed_result.context
                    continue
                if (
                    isinstance(reason, ssl_mod.SSLError)
                    or attempt == max_attempts - 1
                ):
                    raise RuntimeError(
                        "Webhook connection failed: "
                        + _webhook_connection_error(reason)
                    ) from exc
                failure = _webhook_connection_error(reason)
                delay = _WEBHOOK_RETRY_DELAYS_SECONDS[attempt]
                attempt += 1

            if self.logger:
                _log_event(
                    self.logger,
                    "Webhook notification retry scheduled",
                    level=WARNING,
                    job=notification.job,
                    target=notification_target_summary("webhook", url),
                    failed_attempt=attempt,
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
            raise RuntimeError(f"Failed to send email ({type(e).__name__})") from e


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
    delivery_issues: list[DeliveryIssue] | None = None,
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
    
    sender = NotificationSender(
        configs,
        logger=logger,
        webhook_failures=webhook_failures,
        delivery_issues=delivery_issues,
    )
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
    warnings: Optional[list[str]] = None,
    webhook_failures: set[WebhookFailure] | None = None,
    delivery_issues: list[DeliveryIssue] | None = None,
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

    if success and warnings:
        status: NotificationStatus = "warning"
        subject = f"Setup complete with warnings: {system_type} on {identifier}"
        message = (
            f"Setup of {system_type} on {identifier} completed, "
            "but some upstream updates were deferred."
        )
    elif success:
        status = "good"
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
    if warnings:
        details_parts.append(f"\nDeferred updates ({len(warnings)}):")
        for warning in warnings:
            details_parts.append(f"  - {warning}")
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
        delivery_issues=delivery_issues,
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

    handlers: list[Any] = [_reject_webhook_redirects()()]
    if request.type == "https":
        handlers.append(
            urllib.request.HTTPSHandler(
                context=panel_tls or _webhook_ssl_context(strict_https, ca_file),
            )
        )
    opener = urllib.request.build_opener(*handlers)
    return opener.open(request, timeout=NETWORK_TIMEOUT_SECONDS)


def _probe_setup_webhook(
    target: str,
    *,
    automatic: bool = False,
    warnings_out: list[DeliveryIssue] | None = None,
    logger: Optional[Logger] = None,
) -> None:
    """Enroll eligible HTTPS targets without sending notification data."""
    import http.client
    import urllib.error
    import urllib.parse
    import urllib.request

    ssl_mod = _lazy("ssl")
    request_url, _, digest = _webhook_request_target(target)
    context = _panel_context_for_target(request_url, digest, enroll=True, automatic=automatic)
    parsed = urllib.parse.urlsplit(request_url)
    panel = automatic or digest is not None

    def check_listener(tls: ssl.SSLContext | None) -> None:
        if not panel:
            # Generic listeners may log every request. A handshake is enough.
            peer = http.client.HTTPSConnection(
                parsed.hostname, parsed.port or 443, context=_webhook_ssl_context(), timeout=10,
            )
            try:
                peer.connect()
            finally:
                peer.close()
            return
        origin = parsed._replace(path="/", query="").geturl()
        request = urllib.request.Request(origin, method="HEAD")
        try:
            _open_webhook_request(request, panel_tls=tls).close()
        except urllib.error.HTTPError as exc:
            # Any HTTP response confirms the verified panel connection.
            exc.close()

    try:
        check_listener(context)
    except (OSError, http.client.HTTPException) as exc:
        reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        if (
            digest is None
            and context is None
            and isinstance(reason, ssl_mod.SSLCertVerificationError)
            and getattr(reason, "verify_code", None) in _lazy("SELF_SIGNED_VERIFY_CODES")
        ):
            self_signed_result = _lazy("verify_self_signed_context")(request_url)
            if self_signed_result.warnings:
                target_summary = notification_target_summary("webhook", target)
                for warning in self_signed_result.warnings:
                    issue = DeliveryIssue(
                        target=target_summary,
                        category=WebhookFailure.CERTIFICATE_WARNING,
                        summary=warning.summary,
                        guidance=warning.guidance,
                        warning=True,
                    )
                    if warnings_out is not None:
                        warnings_out.append(issue)
                    if logger:
                        _log_event(
                            logger,
                            "Self-signed webhook certificate warning",
                            level=WARNING,
                            job="setup",
                            target=target_summary,
                            warning=format_delivery_issue(issue, include_target=False),
                        )
            if panel:
                check_listener(self_signed_result.context)
        else:
            raise RuntimeError("Could not verify the webhook HTTPS listener") from exc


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
