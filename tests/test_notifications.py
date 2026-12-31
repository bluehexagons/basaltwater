"""Tests for lib/notifications.py: config parsing, notification objects, sender logic."""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import logging
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from contextlib import nullcontext
from email.message import Message
from urllib.error import HTTPError, URLError
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from lib.notifications import (
    NotificationConfig,
    Notification,
    NotificationSender,
    WebhookFailure,
    _RejectWebhookRedirects,
    _open_webhook_request,
    _webhook_ssl_context,
    load_notification_configs_from_state,
    notification_target_summary,
    notification_configs_from_state,
    parse_notification_args,
    send_notification_safe,
    send_setup_notification,
    validate_notification_args,
)


class TestNotificationConfig(unittest.TestCase):
    def test_from_string_webhook(self):
        config = NotificationConfig.from_string('webhook:https://example.com/hook')
        self.assertEqual(config.type, 'webhook')
        self.assertEqual(config.target, 'https://example.com/hook')

    def test_from_string_mailbox(self):
        config = NotificationConfig.from_string('mailbox:admin@example.com')
        self.assertEqual(config.type, 'mailbox')
        self.assertEqual(config.target, 'admin@example.com')

    def test_from_string_invalid_type(self):
        with self.assertRaises(ValueError):
            NotificationConfig.from_string('sms:+1234567890')

    def test_from_string_no_colon(self):
        with self.assertRaises(ValueError):
            NotificationConfig.from_string('invalid')

    def test_string_and_repr_redact_sensitive_webhook_components(self):
        token = "a" * 43
        config = NotificationConfig(
            type='webhook',
            target=f'https://hooks.example.com/private/token?secret=yes#{token}',
        )

        self.assertEqual(str(config), 'webhook:https://hooks.example.com')
        self.assertNotIn('private', repr(config))
        self.assertNotIn('secret', repr(config))
        self.assertNotIn(token, repr(config))

    def test_target_summary_keeps_only_routing_safe_components(self):
        self.assertEqual(
            notification_target_summary(
                "webhook",
                "https://[2001:db8::20]:9443/private?token=secret",
            ),
            "https://[2001:db8::20]:9443",
        )
        self.assertEqual(
            notification_target_summary("mailbox", "operator@example.com"),
            "*@example.com",
        )
        self.assertEqual(
            notification_target_summary(
                "mailbox",
                "operator@example.com\nInjected: value",
            ),
            "unknown mailbox",
        )
        self.assertEqual(
            notification_target_summary(
                "webhook",
                "https://operator:secret@hooks.example.com/ingest",
            ),
            "unknown webhook",
        )


class TestNotification(unittest.TestCase):
    def test_to_dict(self):
        n = Notification(subject='Test', job='sync', status='good', message='All ok')
        d = n.to_dict()
        self.assertEqual(d['schema_version'], 2)
        self.assertEqual(d['event']['type'], 'sync')
        self.assertRegex(d['event']['id'], r'^[a-f0-9]{32}$')
        self.assertTrue(d['event']['occurred_at'].endswith('+00:00'))
        self.assertEqual(d['event']['state'], 'success')
        self.assertEqual(d['event']['status'], 'good')
        self.assertEqual(d['operator']['subject'], 'Test')
        self.assertEqual(d['operator']['job'], 'sync')
        self.assertEqual(d['operator']['what_happened'], 'All ok')
        self.assertEqual(d['operator']['suggested_actions'], [])
        self.assertEqual(d['operator']['details'], '')
        self.assertEqual(d['data'], {})

    def test_to_dict_includes_empty_details_when_absent(self):
        n = Notification(subject='Test', job='sync', status='good', message='ok', details=None)
        d = n.to_dict()
        self.assertEqual(d['operator']['details'], '')

    def test_rejects_invalid_custom_event_identity_and_occurrence_time(self):
        with self.assertRaisesRegex(ValueError, "event ID"):
            Notification(
                subject='Test',
                job='sync',
                status='good',
                message='ok',
                event_id='short',
            )
        with self.assertRaisesRegex(ValueError, "occurrence time"):
            Notification(
                subject='Test',
                job='sync',
                status='good',
                message='ok',
                occurred_at='2026-09-03T10:00:00',
            )

    def test_to_dict_includes_details(self):
        n = Notification(subject='Test', job='sync', status='error', message='fail', details='traceback')
        d = n.to_dict()
        self.assertEqual(d['operator']['details'], 'traceback')

    def test_to_dict_includes_hostname(self):
        n = Notification(subject='Test', job='sync', status='good', message='ok')
        d = n.to_dict()
        self.assertIn('system', d['operator'])
        self.assertIsInstance(d['operator']['system'], str)
        self.assertTrue(d['operator']['system'])  # system should be non-empty

    def test_hostname_default_is_gethostname(self):
        n = Notification(subject='Test', job='sync', status='good', message='ok')
        self.assertEqual(n.hostname, socket.gethostname())

    def test_to_dict_includes_structured_data(self):
        n = Notification(
            subject='Test',
            job='security_monitor',
            status='warning',
            message='event',
            data={'schema_version': 1, 'events': [{'type': 'fail2ban'}]},
        )

        self.assertEqual(n.to_dict()['data']['schema_version'], 1)
        self.assertEqual(n.to_dict()['data']['events'][0]['type'], 'fail2ban')

    def test_to_dict_includes_common_event_envelope(self):
        n = Notification(
            subject='Source recovered',
            job='security_monitor',
            status='info',
            message='Auditd is readable again',
            event_type='security.source_health',
            state='resolved',
            dedup_key='security_monitor:source-health',
            actions=['No action is required'],
        )

        payload = n.to_dict()

        self.assertEqual(payload['schema_version'], 2)
        self.assertEqual(payload['event']['type'], 'security.source_health')
        self.assertEqual(payload['event']['state'], 'resolved')
        self.assertEqual(payload['event']['status'], 'info')
        self.assertEqual(
            payload['event']['deduplication_key'],
            'security_monitor:source-health',
        )
        self.assertEqual(
            payload['operator']['suggested_actions'],
            ['No action is required'],
        )
        self.assertNotIn('delivery_policy', payload)

    def test_event_identity_is_stable_across_serialization(self):
        notification = Notification(
            subject='Test', job='sync', status='good', message='ok'
        )

        first = notification.to_dict()['event']
        second = notification.to_dict()['event']

        self.assertEqual(first['id'], second['id'])
        self.assertEqual(first['occurred_at'], second['occurred_at'])

    def test_hostname_can_be_overridden(self):
        n = Notification(subject='Test', job='sync', status='good', message='ok', hostname='custom-host')
        self.assertEqual(n.hostname, 'custom-host')
        self.assertEqual(n.to_dict()['operator']['system'], 'custom-host')


class TestNotificationSender(unittest.TestCase):
    def test_empty_configs_returns_true(self):
        sender = NotificationSender([])
        notification = Notification(subject='Test', job='sync', status='good', message='ok')
        self.assertTrue(sender.send(notification))

    def test_signal_policy_suppresses_routine_success(self):
        sender = NotificationSender([NotificationConfig(type='webhook', target='https://example.com/hook')])
        notification = Notification(
            subject='Sync completed',
            job='sync',
            status='good',
            message='No files changed',
            delivery_policy='signal',
        )

        with patch.object(sender, '_send_webhook') as mock_send:
            self.assertTrue(sender.send(notification))

        mock_send.assert_not_called()

    def test_signal_policy_delivers_warning(self):
        sender = NotificationSender([NotificationConfig(type='webhook', target='https://example.com/hook')])
        notification = Notification(
            subject='Sync failed',
            job='sync',
            status='error',
            message='The source was unavailable',
            delivery_policy='signal',
        )

        with patch.object(sender, '_send_webhook') as mock_send:
            self.assertTrue(sender.send(notification))

        mock_send.assert_called_once()

    @patch('subprocess.run')
    def test_mailbox_body_includes_hostname(self, mock_run):
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0, stdout=b'', stderr=b'')
        sender = NotificationSender([NotificationConfig(type='mailbox', target='admin@example.com')])
        notification = Notification(
            subject='Test', job='sync', status='error', message='Something failed', hostname='myserver'
        )
        sender.send(notification)
        _, kwargs = mock_run.call_args
        body = kwargs['input'].decode('utf-8')
        self.assertIn('myserver', body)

    @patch('subprocess.run')
    def test_mailbox_body_includes_details(self, mock_run):
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0, stdout=b'', stderr=b'')
        sender = NotificationSender([NotificationConfig(type='mailbox', target='admin@example.com')])
        notification = Notification(
            subject='Test', job='scrub', status='error',
            message='Unrepairable corruption',
            details='Unrepairable files:\n  - movies/film.mkv',
        )
        sender.send(notification)
        _, kwargs = mock_run.call_args
        body = kwargs['input'].decode('utf-8')
        self.assertIn('Details:', body)
        self.assertIn('movies/film.mkv', body)

    @patch('subprocess.run')
    def test_mailbox_body_includes_structured_data(self, mock_run):
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0, stdout=b'', stderr=b'')
        sender = NotificationSender([NotificationConfig(type='mailbox', target='admin@example.com')])
        notification = Notification(
            subject='Test',
            job='security_monitor',
            status='warning',
            message='Security event',
            data={'events': [{'type': 'ssh_authentication', 'failure_count': 7}]},
        )

        sender.send(notification)
        body = mock_run.call_args.kwargs['input'].decode('utf-8')
        self.assertIn('Machine-readable event data (JSON):', body)
        self.assertIn('ssh_authentication', body)

    @patch('subprocess.run')
    def test_mailbox_body_omits_details_section_when_absent(self, mock_run):
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0, stdout=b'', stderr=b'')
        sender = NotificationSender([NotificationConfig(type='mailbox', target='admin@example.com')])
        notification = Notification(subject='Test', job='sync', status='good', message='ok')
        sender.send(notification)
        _, kwargs = mock_run.call_args
        body = kwargs['input'].decode('utf-8')
        self.assertNotIn('Details:', body)

    def test_failure_logs_redacted_target(self):
        log_stream = io.StringIO()
        logger = logging.getLogger('test.notifications.sender.failure')
        logger.handlers = []
        logger.propagate = False
        handler = logging.StreamHandler(log_stream)
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)

        sender = NotificationSender(
            [NotificationConfig(type='mailbox', target='admin@example.com')],
            logger=logger,
        )
        notification = Notification(subject='Test', job='sync', status='error', message='Something failed')

        with patch.object(sender, '_send_mailbox', side_effect=Exception('boom')):
            self.assertFalse(sender.send(notification))

        output = log_stream.getvalue()
        self.assertIn('Notification delivery failed', output)
        self.assertIn("job='sync'", output)
        self.assertIn("notification_type='mailbox'", output)
        self.assertIn("target='*@example.com'", output)
        self.assertNotIn('admin@example.com', output)

    @patch('lib.notifications._open_webhook_request')
    def test_webhook_success_logs_redacted_target(self, mock_open):
        log_stream = io.StringIO()
        logger = logging.getLogger('test.notifications.sender.webhook')
        logger.handlers = []
        logger.propagate = False
        handler = logging.StreamHandler(log_stream)
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)

        response = unittest.mock.MagicMock()
        response.__enter__.return_value.status = 204
        response.__exit__.return_value = False
        mock_open.return_value = response

        sender = NotificationSender(
            [NotificationConfig(type='webhook', target='https://hooks.example.com/path?token=secret')],
            logger=logger,
        )
        notification = Notification(subject='Test', job='sync', status='good', message='ok')

        self.assertTrue(sender.send(notification))

        output = log_stream.getvalue()
        self.assertIn('Webhook notification sent', output)
        self.assertIn("target='https://hooks.example.com'", output)
        self.assertNotIn('token=secret', output)
        self.assertNotIn('/path', output)

        request = mock_open.call_args.args[0]
        payload = json.loads(request.data.decode('utf-8'))
        self.assertEqual(payload['schema_version'], 2)
        self.assertEqual(payload['operator']['subject'], 'Test')
        self.assertEqual(payload['operator']['what_happened'], 'ok')
        self.assertEqual(payload['operator']['suggested_actions'], [])
        self.assertEqual(payload['operator']['details'], '')
        self.assertEqual(
            request.get_header('X-basaltwater-event-id'),
            payload['event']['id'],
        )

    @patch('lib.notifications._open_webhook_request')
    def test_webhook_fragment_is_sent_as_bearer_token_not_in_url(self, mock_open):
        response = unittest.mock.MagicMock()
        response.__enter__.return_value.status = 202
        response.__exit__.return_value = False
        mock_open.return_value = response
        token = "a" * 43
        sender = NotificationSender(
            [
                NotificationConfig(
                    type='webhook',
                    target=f'https://panel.example/api/v1/notifications#{token}',
                )
            ]
        )

        self.assertTrue(
            sender.send(
                Notification(
                    subject='Test',
                    job='sync',
                    status='good',
                    message='ok',
                )
            )
        )

        request = mock_open.call_args.args[0]
        self.assertEqual(
            request.full_url,
            'https://panel.example/api/v1/notifications',
        )
        self.assertEqual(request.get_header('Authorization'), f'Bearer {token}')
        self.assertNotIn(token, request.full_url)

    @patch('lib.notifications._open_webhook_request')
    def test_webhook_requires_verified_tls_by_default(self, mock_open):
        response = unittest.mock.MagicMock()
        response.__enter__.return_value.status = 202
        response.__exit__.return_value = False
        mock_open.return_value = response
        sender = NotificationSender(
            [NotificationConfig(type='webhook', target='https://panel.example/hook')]
        )

        self.assertTrue(
            sender.send(
                Notification(subject='Test', job='sync', status='good', message='ok')
            )
        )

        self.assertTrue(mock_open.call_args.kwargs['strict_https'])

    @patch('lib.notifications._open_webhook_request')
    def test_webhook_private_ca_is_forwarded_to_request(self, mock_open):
        response = unittest.mock.MagicMock()
        response.__enter__.return_value.status = 202
        response.__exit__.return_value = False
        mock_open.return_value = response
        sender = NotificationSender(
            [
                NotificationConfig(
                    type='webhook',
                    target='https://panel.example/hook',
                    ca_file="/fixture/private-ca.pem",
                )
            ]
        )

        self.assertTrue(
            sender.send(
                Notification(subject='Test', job='sync', status='good', message='ok')
            )
        )

        self.assertTrue(mock_open.call_args.kwargs['strict_https'])
        self.assertEqual(mock_open.call_args.kwargs['ca_file'], "/fixture/private-ca.pem")

    @patch('lib.notifications.time.sleep')
    @patch('lib.notifications._open_webhook_request')
    def test_webhook_retries_transient_failures_with_the_same_event_id(
        self, mock_open, mock_sleep
    ):
        headers = Message()
        headers['Retry-After'] = '2'
        unavailable = HTTPError(
            'https://hooks.example.com/secret',
            503,
            'Unavailable',
            headers,
            None,
        )
        response = unittest.mock.MagicMock()
        response.__enter__.return_value.status = 205
        response.__exit__.return_value = False
        mock_open.side_effect = [unavailable, response]
        notification = Notification(
            subject='Test', job='sync', status='warning', message='retry me'
        )
        sender = NotificationSender(
            [NotificationConfig(type='webhook', target='https://hooks.example.com/secret')]
        )

        self.assertTrue(sender.send(notification))

        self.assertEqual(mock_open.call_count, 2)
        mock_sleep.assert_called_once_with(2.0)
        event_ids = [
            call.args[0].get_header('X-basaltwater-event-id')
            for call in mock_open.call_args_list
        ]
        self.assertEqual(event_ids, [notification.event_id, notification.event_id])

    @patch('lib.notifications.time.sleep')
    @patch('lib.notifications._open_webhook_request')
    def test_webhook_retries_a_disconnect_before_the_response(self, mock_open, mock_sleep):
        response = unittest.mock.MagicMock()
        response.__enter__.return_value.status = 202
        mock_open.side_effect = [http.client.RemoteDisconnected("Response connection closed"), response]
        sender = NotificationSender([NotificationConfig(type="webhook", target="https://hooks.example.com/hook")])
        event = Notification("test", "sync", "warning", "retry me")

        self.assertTrue(sender.send(event))

        first, second = (call.args[0] for call in mock_open.call_args_list)
        self.assertEqual(first.data, second.data)
        self.assertEqual(first.get_header("X-basaltwater-event-id"), event.event_id)
        self.assertEqual(second.get_header("X-basaltwater-event-id"), event.event_id)
        mock_sleep.assert_called_once_with(1.0)

    @patch('lib.notifications.time.sleep')
    @patch('lib.notifications._open_webhook_request')
    def test_webhook_does_not_retry_permanent_http_failure(
        self, mock_open, mock_sleep
    ):
        mock_open.side_effect = HTTPError(
            'https://hooks.example.com/secret',
            401,
            'Unauthorized',
            Message(),
            None,
        )
        sender = NotificationSender(
            [NotificationConfig(type='webhook', target='https://hooks.example.com/secret')]
        )

        self.assertFalse(
            sender.send(
                Notification(
                    subject='Test', job='sync', status='error', message='failed'
                )
            )
        )

        mock_open.assert_called_once()
        mock_sleep.assert_not_called()

    @patch('lib.notifications.time.sleep')
    @patch('lib.notifications._open_webhook_request')
    def test_webhook_does_not_retry_tls_failure(self, mock_open, mock_sleep):
        mock_open.side_effect = URLError(ssl.SSLError("TLS negotiation failed"))
        sender = NotificationSender(
            [NotificationConfig(type='webhook', target='https://hooks.example.com/secret')]
        )

        self.assertFalse(
            sender.send(
                Notification(
                    subject='Test', job='sync', status='error', message='failed'
                )
            )
        )

        mock_open.assert_called_once()
        mock_sleep.assert_not_called()

    def test_redirect_handler_refuses_to_construct_a_followup_request(self):
        handler = _RejectWebhookRedirects()

        redirected = handler.redirect_request(
            urllib.request.Request(
                'https://hooks.example.com/private',
                data=b'{}',
                headers={'Authorization': 'Bearer secret'},
                method='POST',
            ),
            None,
            302,
            'Found',
            Message(),
            'https://attacker.example/collect',
        )

        self.assertIsNone(redirected)

    @patch('urllib.request.build_opener')
    def test_webhook_requests_install_the_no_redirect_handler(self, mock_build):
        response = unittest.mock.MagicMock()
        mock_build.return_value.open.return_value = response
        request = urllib.request.Request(
            'https://hooks.example.com/private',
            data=b'{}',
            method='POST',
        )

        self.assertIs(_open_webhook_request(request, strict_https=True), response)

        handler = mock_build.call_args.args[0]
        self.assertIsInstance(handler, _RejectWebhookRedirects)
        https_handler = mock_build.call_args.args[1]
        self.assertIsInstance(https_handler, urllib.request.HTTPSHandler)
        self.assertEqual(https_handler._context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(https_handler._context.check_hostname)
        mock_build.return_value.open.assert_called_once_with(
            request,
            timeout=30,
        )

    @patch('urllib.request.build_opener')
    def test_webhook_requests_install_verified_tls_handler_by_default(self, mock_build):
        response = unittest.mock.MagicMock()
        mock_build.return_value.open.return_value = response
        request = urllib.request.Request(
            'https://hooks.example.com/private',
            data=b'{}',
            method='POST',
        )

        self.assertIs(_open_webhook_request(request), response)

        https_handler = mock_build.call_args.args[1]
        self.assertIsInstance(https_handler, urllib.request.HTTPSHandler)
        self.assertEqual(https_handler._context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(https_handler._context.check_hostname)

    @patch('urllib.request.build_opener')
    def test_open_webhook_request_loads_redirect_handler_without_prior_import(self, mock_build):
        import lib.notifications as notifications_mod

        saved = notifications_mod.__dict__.pop("_RejectWebhookRedirects", None)
        try:
            response = unittest.mock.MagicMock()
            mock_build.return_value.open.return_value = response
            request = urllib.request.Request(
                'http://127.0.0.1:8123/api/webhook/fixture',
                data=b'{}',
                method='POST',
            )
            self.assertIs(_open_webhook_request(request), response)
            self.assertIn("_RejectWebhookRedirects", notifications_mod.__dict__)
            self.assertIsInstance(mock_build.call_args.args[0], notifications_mod._RejectWebhookRedirects)
        finally:
            if saved is not None:
                notifications_mod.__dict__["_RejectWebhookRedirects"] = saved

    def test_cold_http_webhook_delivery_succeeds_end_to_end(self):
        import http.server
        import threading

        received: list[tuple[str, dict[str, object]]] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                received.append((self.path, body))
                self.send_response(200)
                self.end_headers()

            def log_message(self, format, *args):
                del format, args

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            script = (
                "import sys\n"
                "from lib.notifications import send_setup_notification\n"
                f"ok = send_setup_notification([['webhook', 'http://127.0.0.1:{port}/api/webhook/fixture']], "
                "'agent_vm', 'vm.example', True)\n"
                "sys.exit(0 if ok else 1)\n"
            )
            result = subprocess.run(
                [sys.executable, "-c", script],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
        finally:
            server.shutdown()
            server.server_close()

        self.assertEqual(len(received), 1)
        path, payload = received[0]
        self.assertEqual(path, "/api/webhook/fixture")
        self.assertEqual(payload["schema_version"], 2)
        self.assertEqual(payload["event"]["type"], "setup")

    def test_webhook_tls_context_allows_unverified_certificates_on_opt_out(self):
        context = _webhook_ssl_context(False)

        self.assertEqual(context.verify_mode, ssl.CERT_NONE)
        self.assertFalse(context.check_hostname)

    def test_webhook_tls_context_requires_normal_certificate_checks_in_strict_mode(self):
        context = _webhook_ssl_context(True)

        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)

    @patch("lib.notifications.ssl.create_default_context")
    def test_private_ca_augments_default_context_and_load_failure_stops_delivery(self, create_context):
        context = create_context.return_value
        self.assertIs(_webhook_ssl_context(ca_file="/fixture/private-ca.pem"), context)
        create_context.assert_called_once_with()
        context.load_verify_locations.assert_called_once_with(cafile="/fixture/private-ca.pem")
        context.load_verify_locations.side_effect = OSError("private path")
        with self.assertRaisesRegex(RuntimeError, "Could not load the notification CA file"):
            _webhook_ssl_context(ca_file="/fixture/missing-ca.pem")


class TestParseNotificationArgs(unittest.TestCase):
    def test_none_args(self):
        self.assertEqual(parse_notification_args(None), [])

    def test_empty_list(self):
        self.assertEqual(parse_notification_args([]), [])

    def test_valid_webhook(self):
        configs = parse_notification_args([['webhook', 'https://example.com/hook']])
        self.assertEqual(len(configs), 1)
        self.assertEqual(configs[0].type, 'webhook')
        self.assertTrue(configs[0].strict_https)

    def test_strict_https_is_applied_to_webhook_targets(self):
        configs = parse_notification_args(
            [['webhook', 'https://example.com/hook']],
            strict_https=True,
        )

        self.assertTrue(configs[0].strict_https)

    def test_valid_mailbox(self):
        configs = parse_notification_args([['mailbox', 'admin@example.com']])
        self.assertEqual(len(configs), 1)
        self.assertEqual(configs[0].type, 'mailbox')

    def test_multiple(self):
        configs = parse_notification_args([
            ['webhook', 'https://hook1.com'],
            ['mailbox', 'user@example.com'],
        ])
        self.assertEqual(len(configs), 2)

    def test_duplicate_targets_are_normalized_and_sent_once(self):
        configs = parse_notification_args(
            [
                ['webhook', ' https://example.com/hook '],
                ['webhook', 'https://example.com/hook'],
            ]
        )

        self.assertEqual(len(configs), 1)
        self.assertEqual(configs[0].target, 'https://example.com/hook')

    def test_invalid_type_skipped(self):
        configs = parse_notification_args([['sms', '+1234']])
        self.assertEqual(len(configs), 0)

    def test_wrong_arg_count_skipped(self):
        configs = parse_notification_args([['webhook']])
        self.assertEqual(len(configs), 0)


class TestValidateNotificationArgs(unittest.TestCase):
    def test_valid_webhook_notification(self):
        validate_notification_args([['webhook', 'https://example.com/hook']])

    def test_valid_mailbox_notification(self):
        validate_notification_args([['mailbox', 'admin@example.com']])

    def test_invalid_webhook_url_raises(self):
        with self.assertRaisesRegex(ValueError, "Invalid webhook URL"):
            validate_notification_args([['webhook', 'ftp://example.com/hook']])

    def test_invalid_webhook_error_does_not_reflect_credentials(self):
        target = "https://operator:supersecret@hooks.example.com/ingest"

        with self.assertRaises(ValueError) as raised:
            validate_notification_args([["webhook", target]])

        self.assertEqual(str(raised.exception), "Invalid webhook URL")
        self.assertNotIn("supersecret", str(raised.exception))

    def test_invalid_mailbox_raises(self):
        with self.assertRaisesRegex(ValueError, "Invalid mailbox address"):
            validate_notification_args([['mailbox', 'not-an-email']])

    def test_wrong_arg_count_raises(self):
        with self.assertRaisesRegex(ValueError, "--notify requires TYPE and TARGET"):
            validate_notification_args([['webhook']])

    def test_bearer_fragment_requires_https_and_urlsafe_token(self):
        token = "a" * 43
        validate_notification_args(
            [['webhook', f'https://panel.example/api/v1/notifications#{token}']]
        )
        with self.assertRaisesRegex(ValueError, "Invalid webhook URL"):
            validate_notification_args(
                [['webhook', f'http://panel.example/api/v1/notifications#{token}']]
            )
        with self.assertRaisesRegex(ValueError, "Invalid webhook URL"):
            validate_notification_args(
                [['webhook', 'https://panel.example/api/v1/notifications#short']]
            )

    def test_mailbox_target_cannot_be_interpreted_as_a_command_option(self):
        with self.assertRaisesRegex(ValueError, "Invalid mailbox address"):
            validate_notification_args([['mailbox', '-f@example.com']])

    def test_webhook_target_rejects_control_characters(self):
        with self.assertRaisesRegex(ValueError, "Invalid webhook URL"):
            validate_notification_args(
                [['webhook', 'https://example.com/hook\nInjected: value']]
            )


class TestPanelTrust(unittest.TestCase):
    token = "x" * 43
    pem = b"fixture CA\n"
    digest = hashlib.sha256(pem).hexdigest()
    url = "https://panel.example:8443/api/v1/notifications"
    target = f"{url}#{token}.ca-sha256={digest}"

    def setUp(self):
        self.cache = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("lib.notification_trust._cache_path", return_value=self.cache / "ca.json"))
        self.connection = self.enterContext(patch("lib.notification_trust.http.client.HTTPConnection"))
        self.response = self.connection.return_value.getresponse.return_value.__enter__.return_value
        self.response.status = 200
        self.response.read.return_value = self.pem
        self.post = self.enterContext(patch("lib.notifications._open_webhook_request"))
        self.post.return_value.__enter__.return_value.status = 202
        self.specs = [["webhook", self.target]]

    def test_setup_enrolls_once_and_scheduled_delivery_rechecks_cached_bytes(self):
        with patch.object(ssl.SSLContext, "load_verify_locations") as load:
            self.assertTrue(send_setup_notification(self.specs, "server_lite", "vm.example", True))
            self.connection.assert_called_once_with("panel.example", 8442, timeout=10)
            self.connection.return_value.request.assert_called_once_with("GET", "/basaltwater-ca.crt")
            self.connection.return_value.close.assert_called_once()
            config, = notification_configs_from_state({
                "notify_specs": self.specs, "notification_strict_https": False,
                "notification_allow_unverified_https": True,
            })
            sender = NotificationSender([config])
            event = Notification("test", "sync", "good", "ok")
            self.assertTrue(sender.send(event))
            self.assertEqual(load.call_count, 2)
            load.assert_called_with(cadata=self.pem.decode())
            self.assertEqual(self.post.call_count, 2)
            for call in self.post.call_args_list:
                request = call.args[0]
                self.assertEqual(request.full_url, self.url)
                self.assertEqual(request.get_header("Authorization"), "Bearer " + self.token)
                context = call.kwargs["panel_tls"]
                self.assertTrue(context.check_hostname)
                self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
            cache, = self.cache.iterdir()
            cache.write_text(json.dumps("changed"))
            self.assertFalse(sender.send(event))
            self.assertEqual(self.post.call_count, 2)
            self.connection.assert_called_once()

    def test_enrollment_failure_never_posts_or_persists(self):
        for status, data in ((302, self.pem), (200, b"changed"), (200, self.pem), (200, b"x" * 65537)):
            with self.subTest(status=status, size=len(data)):
                self.response.status = status
                self.response.read.return_value = data
                failures = set()
                self.assertFalse(send_setup_notification(
                    self.specs, "server_lite", "vm.example", True, webhook_failures=failures,
                ))
                self.assertEqual(failures, {WebhookFailure.PANEL_CA})
                self.assertEqual(list(self.cache.iterdir()), [])
                self.post.assert_not_called()

    def test_quiet_setup_enrolls_and_probes_without_credentials_and_off_stays_offline(self):
        specs = [["webhook", self.target.replace("#", "?secret=example#")]]
        with patch.object(ssl.SSLContext, "load_verify_locations"):
            for level in ("off", "warning", "error"):
                self.post.reset_mock()
                self.assertTrue(send_setup_notification(
                    specs, "server_lite", "vm.example", True, notification_level=level,
                ))
                if level == "off":
                    self.connection.assert_not_called()
                    self.post.assert_not_called()
                else:
                    self.connection.assert_called_once()
                    self.assertTrue((self.cache / "ca.json").is_file())
                    self.post.assert_called_once()
                    self.post.return_value.close.assert_called_once()
                    request = self.post.call_args.args[0]
                    self.assertEqual(request.full_url, "https://panel.example:8443/")
                    self.assertEqual(request.get_method(), "HEAD")
                    self.assertIsNone(request.data)
                    self.assertEqual(request.header_items(), [])
                    context = self.post.call_args.kwargs["panel_tls"]
                    self.assertTrue(context.check_hostname)
                    self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)

    @patch.object(ssl.SSLContext, "load_verify_locations")
    def test_quiet_setup_checks_tls_without_requiring_http_success(self, _load):
        body = io.BytesIO()
        self.post.side_effect = HTTPError(self.url, 401, "Unauthorized", Message(), body)
        self.assertTrue(send_setup_notification(
            self.specs, "server_lite", "vm.example", True, notification_level="warning",
        ))
        self.assertTrue(body.closed)

    @patch.object(ssl.SSLContext, "load_verify_locations")
    def test_quiet_setup_surfaces_listener_failures(self, _load):
        for error, category in (
            (ssl.SSLCertVerificationError("Wrong hostname"), WebhookFailure.CERTIFICATE),
            (ConnectionRefusedError(), WebhookFailure.CONNECTION),
        ):
            with self.subTest(category=category):
                self.post.reset_mock()
                self.post.side_effect = URLError(error)
                failures = set()
                self.assertFalse(send_setup_notification(
                    self.specs, "server_lite", "vm.example", True, notification_level="error",
                    webhook_failures=failures,
                ))
                self.assertEqual(failures, {category})
                self.post.assert_called_once()
                self.assertEqual(self.post.call_args.args[0].get_method(), "HEAD")

    def test_invalid_or_insecure_pins_fail_validation_offline(self):
        for target in (self.target[:-1], self.target + "z", self.target.replace("https:", "http:"),
                       self.target.replace(self.token, ""), self.target.replace("panel.example", "bad%host")):
            with self.assertRaises(ValueError):
                validate_notification_args([["webhook", target]])
        self.connection.assert_not_called()
        self.post.assert_not_called()

    def test_lan_panel_requires_private_ip_panel_link(self):
        from lib.interactive_setup import prompt_for_webhook_targets

        for url in (
            self.url,
            self.url.replace("panel.example", "203.0.113.1"),
            self.url.replace("panel.example", "192.168.1.42").replace("/api/v1/notifications", "/hook"),
            self.url.replace("panel.example", "192.168.1.42") + "?secret=example",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                prompt_for_webhook_targets([["lan-panel", url + "#" + self.token]])
        for host in ("192.168.1.42", "[fd12::1]"):
            target = self.url.replace("panel.example", host) + "#" + self.token
            specs = [["lan-panel", "-"]]
            with patch("sys.stdin.isatty", return_value=True), patch("getpass.getpass", return_value=target):
                prompt_for_webhook_targets(specs)
            self.assertEqual(specs, [["webhook", target + ".ca-lan"]])
            pinned = [["lan-panel", target + ".ca-sha256=" + self.digest]]
            prompt_for_webhook_targets(pinned)
            self.assertEqual(pinned, [["webhook", target + ".ca-sha256=" + self.digest]])
        self.connection.assert_not_called()

    def test_lan_panel_enrolls_only_during_setup_then_reuses_its_pin(self):
        target = f"https://192.168.1.42:8443/api/v1/notifications#{self.token}.ca-lan"
        specs = [["webhook", target]]
        state = self.cache / "local" / "panel.json"
        configs = notification_configs_from_state({"notify_specs": specs})
        event = Notification("test", "sync", "warning", "Fixture alert")
        failures = set()
        sender = NotificationSender(configs, webhook_failures=failures)
        with patch("lib.notification_trust._lan_pin_path", return_value=(state, os.geteuid())), \
                patch("lib.notification_trust.resource_lock", return_value=nullcontext()), \
                patch("lib.notification_trust.http.client.HTTPSConnection") as probe, \
                patch.object(ssl.SSLContext, "load_verify_locations"):
            self.assertFalse(sender.send(event))
            self.assertEqual(failures, {WebhookFailure.PANEL_CA})
            self.connection.assert_not_called()
            self.post.assert_not_called()
            self.assertFalse(state.exists())

            self.assertTrue(send_setup_notification(specs, "server_lite", "vm.example", True))
            self.connection.return_value.request.assert_called_once_with("GET", "/basaltwater-ca.crt")
            probe.assert_called_once()
            self.assertEqual(probe.call_args.args, ("192.168.1.42", 8443))
            probe.return_value.connect.assert_called_once()
            probe.return_value.request.assert_not_called()
            self.assertEqual(json.loads(state.read_text()), {"certificate": self.pem.decode(), "sha256": self.digest})
            self.assertTrue(sender.send(event))
            self.assertEqual(self.post.call_count, 2)
            request = self.post.call_args.args[0]
            self.assertEqual(request.get_header("Authorization"), "Bearer " + self.token)
            self.assertEqual(request.full_url, target.partition("#")[0])
            tls = self.post.call_args.kwargs["panel_tls"]
            self.assertTrue(tls.check_hostname)
            self.assertEqual(tls.verify_mode, ssl.CERT_REQUIRED)
            self.connection.assert_called_once()

            state.write_text(json.dumps({"certificate": "changed", "sha256": self.digest}))
            self.assertFalse(send_setup_notification(specs, "server_lite", "vm.example", True))
            self.connection.assert_called_once()
            self.assertEqual(self.post.call_count, 2)

    def test_lan_panel_tls_failure_prevents_pinning_and_delivery(self):
        target = f"https://192.168.1.42/api/v1/notifications#{self.token}.ca-lan"
        state = self.cache / "panel.json"
        with patch("lib.notification_trust._lan_pin_path", return_value=(state, os.geteuid())), \
                patch("lib.notification_trust.resource_lock", return_value=nullcontext()), \
                patch("lib.notification_trust.http.client.HTTPSConnection") as probe, \
                patch.object(ssl.SSLContext, "load_verify_locations"):
            probe.return_value.connect.side_effect = ssl.SSLCertVerificationError("certificate failure")
            self.assertFalse(send_setup_notification([["webhook", target]], "server_lite", "vm.example", True))
            self.assertFalse(state.exists())
            self.post.assert_not_called()


class TestSendSetupNotification(unittest.TestCase):
    @patch('lib.notifications.NotificationSender.send')
    def test_success_notification(self, mock_send):
        mock_send.return_value = True
        result = send_setup_notification(
            notify_specs=[['webhook', 'https://example.com/hook']],
            system_type='server_web',
            host='10.0.0.1',
            success=True,
        )
        self.assertTrue(result)
        mock_send.assert_called_once()
        notification = mock_send.call_args[0][0]
        self.assertEqual(notification.job, 'setup')
        self.assertEqual(notification.status, 'good')
        self.assertIn('server_web', notification.subject)
        self.assertIn('10.0.0.1', notification.subject)
        self.assertIn('successfully', notification.message)

    @patch('lib.notifications.NotificationSender.send')
    def test_failure_notification(self, mock_send):
        mock_send.return_value = True
        result = send_setup_notification(
            notify_specs=[['webhook', 'https://example.com/hook']],
            system_type='server_web',
            host='10.0.0.1',
            success=False,
            errors=["Step 'install_nginx' failed: command error"],
        )
        self.assertTrue(result)
        notification = mock_send.call_args[0][0]
        self.assertEqual(notification.status, 'error')
        self.assertIn('failed', notification.subject)
        self.assertIn('install_nginx', notification.details)

    @patch('lib.notifications.NotificationSender.send')
    def test_failure_with_multiple_errors(self, mock_send):
        mock_send.return_value = True
        errors = ["Error 1", "Error 2"]
        send_setup_notification(
            notify_specs=[['webhook', 'https://example.com/hook']],
            system_type='server_web',
            host='10.0.0.1',
            success=False,
            errors=errors,
        )
        notification = mock_send.call_args[0][0]
        self.assertIn('Errors (2)', notification.details)
        self.assertIn('Error 1', notification.details)
        self.assertIn('Error 2', notification.details)

    def test_no_notify_specs_returns_true(self):
        result = send_setup_notification(
            notify_specs=None,
            system_type='server_web',
            host='10.0.0.1',
            success=True,
        )
        self.assertTrue(result)

    def test_empty_notify_specs_returns_true(self):
        result = send_setup_notification(
            notify_specs=[],
            system_type='server_web',
            host='10.0.0.1',
            success=True,
        )
        self.assertTrue(result)

    @patch('lib.notifications.NotificationSender.send')
    def test_success_no_errors_in_details(self, mock_send):
        mock_send.return_value = True
        send_setup_notification(
            notify_specs=[['webhook', 'https://example.com/hook']],
            system_type='server_lite',
            host='localhost',
            success=True,
        )
        notification = mock_send.call_args[0][0]
        self.assertNotIn('Errors', notification.details)
        self.assertIn('server_lite', notification.details)
        self.assertIn('localhost', notification.details)

    @patch('lib.notifications.NotificationSender.send')
    def test_friendly_name_in_success_subject(self, mock_send):
        mock_send.return_value = True
        send_setup_notification(
            notify_specs=[['webhook', 'https://example.com/hook']],
            system_type='server_lite',
            host='192.168.0.33',
            success=True,
            friendly_name='scrapbox',
        )
        notification = mock_send.call_args[0][0]
        self.assertIn('scrapbox', notification.subject)
        self.assertIn('192.168.0.33', notification.subject)
        self.assertIn('scrapbox', notification.message)

    @patch('lib.notifications.NotificationSender.send')
    def test_friendly_name_in_failure_subject(self, mock_send):
        mock_send.return_value = True
        send_setup_notification(
            notify_specs=[['webhook', 'https://example.com/hook']],
            system_type='server_lite',
            host='192.168.0.33',
            success=False,
            errors=['Step failed'],
            friendly_name='scrapbox',
        )
        notification = mock_send.call_args[0][0]
        self.assertIn('scrapbox', notification.subject)
        self.assertIn('failed', notification.subject)

    @patch('lib.notifications.NotificationSender.send')
    def test_friendly_name_in_details(self, mock_send):
        mock_send.return_value = True
        send_setup_notification(
            notify_specs=[['webhook', 'https://example.com/hook']],
            system_type='server_lite',
            host='localhost',
            success=True,
            friendly_name='mybox',
        )
        notification = mock_send.call_args[0][0]
        self.assertIn('Name: mybox', notification.details)

    @patch('lib.notifications.NotificationSender.send')
    def test_no_friendly_name_no_name_in_details(self, mock_send):
        mock_send.return_value = True
        send_setup_notification(
            notify_specs=[['webhook', 'https://example.com/hook']],
            system_type='server_lite',
            host='localhost',
            success=True,
        )
        notification = mock_send.call_args[0][0]
        self.assertNotIn('Name:', notification.details)

    @patch('lib.notifications.NotificationSender.send')
    def test_no_friendly_name_host_only_in_subject(self, mock_send):
        mock_send.return_value = True
        send_setup_notification(
            notify_specs=[['webhook', 'https://example.com/hook']],
            system_type='server_lite',
            host='10.0.0.1',
            success=True,
        )
        notification = mock_send.call_args[0][0]
        self.assertIn('10.0.0.1', notification.subject)
        # Should not have parentheses around host when no friendly_name
        self.assertNotIn('(', notification.subject)


class TestSendNotificationSafe(unittest.TestCase):
    @patch('lib.notifications.send_notification')
    def test_returns_without_configs(self, mock_send):
        self.assertTrue(send_notification_safe([], "Subject", "job", "info", "msg"))
        mock_send.assert_not_called()

    @patch('lib.notifications.send_notification', side_effect=RuntimeError('boom'))
    def test_suppresses_errors(self, _mock_send):
        send_notification_safe(
            [NotificationConfig(type='webhook', target='https://example.com/hook')],
            "Subject",
            "job",
            "error",
            "msg"
        )

    @patch('lib.notifications.send_notification', side_effect=RuntimeError('boom'))
    def test_logs_structured_warning_when_logger_present(self, _mock_send):
        log_stream = io.StringIO()
        logger = logging.getLogger('test.notifications.safe')
        logger.handlers = []
        logger.propagate = False
        handler = logging.StreamHandler(log_stream)
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)

        send_notification_safe(
            [NotificationConfig(type='webhook', target='https://example.com/hook')],
            "Subject",
            "job",
            "error",
            "msg",
            logger=logger,
        )

        output = log_stream.getvalue()
        self.assertIn('Notification send suppressed after delivery failure', output)
        self.assertIn("job='job'", output)
        self.assertIn("error='boom'", output)

    @patch('lib.notifications.send_notification', return_value=False)
    def test_logs_incomplete_delivery_when_sender_reports_failure(self, _mock_send):
        log_stream = io.StringIO()
        logger = logging.getLogger('test.notifications.incomplete')
        logger.handlers = []
        logger.propagate = False
        handler = logging.StreamHandler(log_stream)
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)

        send_notification_safe(
            [NotificationConfig(type='webhook', target='https://example.com/hook')],
            'Subject',
            'job',
            'warning',
            'msg',
            logger=logger,
        )

        self.assertIn('Notification delivery incomplete', log_stream.getvalue())

    @patch('lib.notifications.send_notification', return_value=True)
    def test_returns_delivery_result(self, _mock_send):
        self.assertTrue(
            send_notification_safe(
                [NotificationConfig(type='webhook', target='https://example.com/hook')],
                'Subject',
                'job',
                'info',
                'msg',
            )
        )


class TestLoadNotificationConfigsFromState(unittest.TestCase):
    def test_saved_verification_policy_preserves_strict_settings_and_uses_default_for_legacy_state(self):
        saved = {
            "notify_specs": [["webhook", "https://panel.example/hook"]],
        }
        for extra, strict in (
            ({}, True),
            ({"notification_strict_https": None}, True),
            ({"notification_strict_https": False}, True),
            ({"notification_strict_https": True}, True),
            ({"notification_strict_https": "invalid"}, True),
            ({"notification_strict_https": False, "notification_allow_unverified_https": True}, False),
            ({"notification_strict_https": False, "notification_ca_file": "/fixture/private-ca.pem"}, True),
        ):
            with self.subTest(extra=extra), patch("lib.machine_state.load_notification_state", return_value=saved | extra):
                config, = load_notification_configs_from_state()
                self.assertEqual(config.strict_https, strict)
                self.assertEqual(config.ca_file, extra.get("notification_ca_file"))

    @patch(
        'lib.machine_state.load_notification_state',
        return_value={
            'notify_specs': [['mailbox', 'ops@example.com']],
            'notification_level': 'warning',
            'notification_strict_https': True,
        },
    )
    def test_loads_readable_notification_state(self, _mock_notification):
        configs = load_notification_configs_from_state()

        self.assertEqual(len(configs), 1)
        self.assertEqual(configs[0].target, 'ops@example.com')
        self.assertEqual(configs[0].level, 'warning')
        self.assertTrue(configs[0].strict_https)

    @patch('lib.machine_state.load_notification_state', return_value=None)
    @patch('lib.machine_state.load_setup_config', side_effect=AssertionError)
    def test_missing_notification_state_does_not_read_full_setup_state(
        self, _mock_setup, _mock_notification
    ):
        self.assertEqual(load_notification_configs_from_state(), [])

    @patch('lib.machine_state.load_notification_state', side_effect=ValueError('bad state'))
    def test_logs_structured_warning_on_load_failure(self, _mock_load):
        log_stream = io.StringIO()
        logger = logging.getLogger('test.notifications.state')
        logger.handlers = []
        logger.propagate = False
        handler = logging.StreamHandler(log_stream)
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)

        self.assertEqual(load_notification_configs_from_state(logger=logger), [])

        output = log_stream.getvalue()
        self.assertIn('Failed to load notification configs from machine state', output)
        self.assertIn("error='bad state'", output)

    @patch(
        'lib.machine_state.load_notification_state',
        return_value={'notify_specs': [['webhook', 'ftp://invalid.example/hook']]},
    )
    def test_rejects_corrupt_saved_notification_targets(self, _mock_load):
        log_stream = io.StringIO()
        logger = logging.getLogger('test.notifications.state.invalid-target')
        logger.handlers = []
        logger.propagate = False
        logger.addHandler(logging.StreamHandler(log_stream))
        logger.setLevel(logging.INFO)

        self.assertEqual(load_notification_configs_from_state(logger=logger), [])
        self.assertIn(
            'Failed to load notification configs from machine state',
            log_stream.getvalue(),
        )

    @patch(
        'lib.machine_state.load_notification_state',
        return_value={
            'notify_specs': [
                ['webhook', 'ftp://invalid.example/hook'],
                ['mailbox', 'ops@example.com'],
            ]
        },
    )
    def test_keeps_valid_saved_targets_when_another_target_is_corrupt(
        self, _mock_load
    ):
        log_stream = io.StringIO()
        logger = logging.getLogger('test.notifications.state.partial-targets')
        logger.handlers = []
        logger.propagate = False
        logger.addHandler(logging.StreamHandler(log_stream))
        logger.setLevel(logging.INFO)

        configs = load_notification_configs_from_state(logger=logger)

        self.assertEqual(len(configs), 1)
        self.assertEqual(configs[0].target, 'ops@example.com')
        self.assertIn('Ignored 1 invalid target(s)', log_stream.getvalue())


class TestSelfSignedDefaultTrust(unittest.TestCase):
    """End-to-end TLS tests for default self-signed trust, sanity checks, and diagnostics."""

    def setUp(self):
        self.tmpdir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        observed = self.tmpdir / "trust" / "observed-self-signed.json"
        self.enterContext(
            patch("lib.notification_trust._observed_self_signed_paths", return_value=[(observed, os.geteuid())])
        )
        self.enterContext(patch("lib.notification_trust.resource_lock", return_value=nullcontext()))
        self.enterContext(patch("lib.notifications.time.sleep"))

    def _make_self_signed(self, name: str, extra_args: list[str], *, rsa: bool = False) -> tuple[str, str]:
        key = str(self.tmpdir / f"{name}.key")
        crt = str(self.tmpdir / f"{name}.crt")
        key_args = ["-newkey", "rsa:2048"] if rsa else ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1"]
        subprocess.run(
            ["openssl", "req", "-x509", "-nodes", *key_args,
             "-keyout", key, "-out", crt, *extra_args],
            check=True, capture_output=True,
        )
        return crt, key

    def _start_https_server(self, cert_file: str, key_file: str, *, status: int = 202):
        import http.server
        import threading

        received: list[tuple[str, str | None, dict[str, object]]] = []

        class QuietTLSServer(http.server.ThreadingHTTPServer):
            def handle_error(self, request, client_address):
                del request, client_address

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                received.append((self.path, self.headers.get("Authorization"), body))
                self.send_response(status)
                self.end_headers()

            def log_message(self, format, *args):
                del format, args

        server = QuietTLSServer(("127.0.0.1", 0), Handler)
        tls_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls_ctx.load_cert_chain(cert_file, key_file)
        server.socket = tls_ctx.wrap_socket(server.socket, server_side=True)
        server._tls_ctx = tls_ctx
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server, port, received

    def test_valid_self_signed_cert_is_trusted_by_default_without_warnings(self):
        crt, key = self._make_self_signed(
            "valid",
            ["-days", "365", "-subj", "/CN=127.0.0.1",
             "-addext", "basicConstraints=critical,CA:FALSE",
             "-addext", "extendedKeyUsage=serverAuth",
             "-addext", "subjectAltName=IP:127.0.0.1"],
            rsa=True,
        )
        _server, port, received = self._start_https_server(crt, key)
        issues = []
        ok = send_setup_notification(
            [["webhook", f"https://127.0.0.1:{port}/api/webhook/secret_hook"]],
            "agent_vm", "vm.example", True, delivery_issues=issues,
        )
        self.assertTrue(ok, issues)
        self.assertEqual(issues, [])
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0][0], "/api/webhook/secret_hook")
        self.assertEqual(received[0][2]["schema_version"], 2)

    def test_strict_https_rejects_self_signed_cert_without_sending_payload(self):
        crt, key = self._make_self_signed(
            "strict",
            ["-days", "365", "-subj", "/CN=127.0.0.1",
             "-addext", "subjectAltName=IP:127.0.0.1"],
        )
        _server, port, received = self._start_https_server(crt, key)
        issues = []
        failures = set()
        ok = send_setup_notification(
            [["webhook", f"https://127.0.0.1:{port}/api/webhook/secret_hook"]],
            "agent_vm", "vm.example", True,
            strict_https=True, webhook_failures=failures, delivery_issues=issues,
        )
        self.assertFalse(ok)
        self.assertEqual(received, [])
        self.assertEqual(failures, {WebhookFailure.CERTIFICATE})
        self.assertEqual(len(issues), 1)
        self.assertIn("strict HTTPS certificate verification failed", issues[0].summary)
        self.assertIn("self-signed certificate", issues[0].summary)
        self.assertNotIn("secret_hook", issues[0].summary + issues[0].guidance)

    def test_expired_self_signed_cert_is_rejected_with_expiry_context(self):
        crt, key = self._make_self_signed(
            "expired",
            ["-not_before", "20200101000000Z", "-not_after", "20210101000000Z",
             "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1"],
        )
        _server, port, received = self._start_https_server(crt, key)
        issues = []
        failures = set()
        ok = send_setup_notification(
            [["webhook", f"https://127.0.0.1:{port}/api/webhook/secret_hook"]],
            "agent_vm", "vm.example", True,
            webhook_failures=failures, delivery_issues=issues,
        )
        self.assertFalse(ok)
        self.assertEqual(received, [])
        self.assertEqual(failures, {WebhookFailure.CERTIFICATE_WARNING})
        self.assertEqual(len(issues), 1)
        self.assertIn("expired", issues[0].summary)
        self.assertIn("2021", issues[0].summary)
        self.assertIn("--notification-allow-unverified-https", issues[0].guidance)

    def test_mismatched_self_signed_cert_is_rejected_with_san_context(self):
        crt, key = self._make_self_signed(
            "mismatch",
            ["-days", "365", "-subj", "/CN=other.local",
             "-addext", "subjectAltName=DNS:other.local"],
        )
        _server, port, received = self._start_https_server(crt, key)
        issues = []
        ok = send_setup_notification(
            [["webhook", f"https://127.0.0.1:{port}/api/webhook/secret_hook"]],
            "agent_vm", "vm.example", True, delivery_issues=issues,
        )
        self.assertFalse(ok)
        self.assertEqual(received, [])
        self.assertEqual(len(issues), 1)
        self.assertIn("IP address mismatch", issues[0].summary)
        self.assertIn("DNS:other.local", issues[0].summary)
        self.assertIn("127.0.0.1", issues[0].summary)

    def test_wrong_eku_self_signed_cert_is_rejected(self):
        crt, key = self._make_self_signed(
            "client_only",
            ["-days", "365", "-subj", "/CN=127.0.0.1",
             "-addext", "extendedKeyUsage=clientAuth",
             "-addext", "subjectAltName=IP:127.0.0.1"],
        )
        _server, port, received = self._start_https_server(crt, key)
        issues = []
        ok = send_setup_notification(
            [["webhook", f"https://127.0.0.1:{port}/api/webhook/secret_hook"]],
            "agent_vm", "vm.example", True, delivery_issues=issues,
        )
        self.assertFalse(ok)
        self.assertEqual(received, [])
        self.assertIn("serverAuth", issues[0].summary)

    def test_quiet_setup_learns_the_generic_receiver_key_without_http(self):
        args = ["-days", "365", "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1"]
        crt, key = self._make_self_signed("quiet", args)
        server, port, received = self._start_https_server(crt, key)
        target = f"https://127.0.0.1:{port}/hook?private=true#" + "x" * 43
        specs = [["webhook", target]]
        store = self.tmpdir / "trust" / "observed-self-signed.json"
        with patch("lib.notifications._open_webhook_request") as request:
            with patch("http.client.HTTPSConnection.connect") as connect:
                self.assertTrue(send_setup_notification(specs, "server_lite", "example.test", True, notification_level="off"))
                connect.assert_not_called()
            self.assertFalse(store.exists())
            self.assertTrue(send_setup_notification(specs, "server_lite", "example.test", True, notification_level="warning"))
            request.assert_not_called()
        self.assertEqual(received, [])
        record = next(iter(json.loads(store.read_text()).values()))
        self.assertRegex(record["spki_sha256"], r"^[a-f0-9]{64}$")

        # The first actual alert can arrive after the listener has renewed.
        subprocess.run(["openssl", "req", "-x509", "-key", key, "-out", crt, *args], check=True, capture_output=True)
        server._tls_ctx.load_cert_chain(crt, key)
        self.assertTrue(send_setup_notification(specs, "server_lite", "example.test", False, notification_level="error"))
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0][1], "Bearer " + "x" * 43)

    def test_self_signed_dns_requires_san_and_a_valid_signature(self):
        for name, options in (("cn-only", []), ("bad-signature", ["-addext", "subjectAltName=DNS:localhost"])):
            with self.subTest(name=name):
                crt, key = self._make_self_signed(name, ["-days", "365", "-subj", "/CN=localhost", *options])
                if name == "bad-signature":
                    invalid = self.tmpdir / "invalid.crt"
                    subprocess.run(["openssl", "x509", "-in", crt, "-badsig", "-out", invalid],
                                   check=True, capture_output=True)
                    crt = str(invalid)
                _server, port, received = self._start_https_server(crt, key)
                issues = []
                self.assertFalse(send_setup_notification(
                    [["webhook", f"https://localhost:{port}/hook"]], "server_lite", "example.test", True,
                    delivery_issues=issues,
                ))
                self.assertEqual(received, [])
                self.assertFalse((self.tmpdir / "trust" / "observed-self-signed.json").exists())
                self.assertIn("signature" if options else "SAN", issues[0].summary)

    def test_self_signed_renewal_upgrades_legacy_pin_only_after_exact_match(self):
        from lib import notification_cli, notification_trust

        args = ["-days", "365", "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1"]
        crt, key = self._make_self_signed("original", args)
        renewed = self.tmpdir / "renewed.crt"
        subprocess.run(
            ["openssl", "req", "-x509", "-key", key, "-out", str(renewed), *args],
            check=True, capture_output=True,
        )
        server, port, received = self._start_https_server(str(renewed), key)
        token = "t" * 43
        target = NotificationConfig("webhook", f"https://127.0.0.1:{port}/hook#{token}")
        sender = NotificationSender([target])
        event = Notification("Alert", "sync", "warning", "Example")
        path = self.tmpdir / "trust" / "observed-self-signed.json"
        path.parent.mkdir(mode=0o700)
        origin = notification_trust._origin_hash("127.0.0.1", port)
        original = hashlib.sha256(ssl.PEM_cert_to_DER_cert(Path(crt).read_text())).hexdigest()
        legacy = {"sha256": original, "first_seen": "first", "last_seen": "last"}
        path.write_text(json.dumps({origin: legacy}))
        path.chmod(0o600)
        self.assertFalse(sender.send(event))
        self.assertEqual(json.loads(path.read_text())[origin], legacy)
        self.assertEqual(received, [])

        server._tls_ctx.load_cert_chain(crt, key)
        self.assertTrue(send_setup_notification(
            [["webhook", target.target]], "server_lite", "example.test", True, notification_level="error",
        ))
        self.assertEqual(received, [])
        upgraded = json.loads(path.read_text())[origin]
        self.assertRegex(upgraded["spki_sha256"], r"^[a-f0-9]{64}$")
        self.assertEqual(upgraded["first_seen"], "first")
        server._tls_ctx.load_cert_chain(renewed, key)
        self.assertIn("TLS verified", notification_cli._probe(target))
        self.assertEqual(json.loads(path.read_text())[origin], upgraded)
        self.assertTrue(sender.send(event))
        self.assertEqual([item[1] for item in received], ["Bearer " + token])
        latest = json.loads(path.read_text())[origin]
        self.assertEqual(latest["sha256"], hashlib.sha256(ssl.PEM_cert_to_DER_cert(renewed.read_text())).hexdigest())
        self.assertEqual(latest["spki_sha256"], upgraded["spki_sha256"])
        self.assertEqual(latest["first_seen"], "first")

        # Even a matching key must authenticate the configured IP.
        subprocess.run(
            ["openssl", "req", "-x509", "-key", key, "-out", str(renewed), *args[:-1], "subjectAltName=IP:127.0.0.2"],
            check=True, capture_output=True,
        )
        server._tls_ctx.load_cert_chain(renewed, key)
        self.assertFalse(sender.send(event))
        self.assertEqual(json.loads(path.read_text())[origin], latest)
        self.assertEqual(len(received), 1)

    def test_changed_self_signed_leaf_stays_blocked_until_trusted_explicitly(self):
        crt1, key1 = self._make_self_signed(
            "first",
            ["-days", "365", "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1"],
        )
        crt2, key2 = self._make_self_signed(
            "second",
            ["-days", "365", "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1"],
        )
        server, port, received = self._start_https_server(crt1, key1)
        first_issues = []
        self.assertTrue(send_setup_notification(
            [["webhook", f"https://127.0.0.1:{port}/api/webhook/hook"]],
            "agent_vm", "vm.example", True, delivery_issues=first_issues,
        ))
        self.assertEqual(first_issues, [])

        # Rotate the listener's self-signed certificate on the same origin.
        server._tls_ctx.load_cert_chain(crt2, key2)

        target = [["webhook", f"https://127.0.0.1:{port}/api/webhook/hook"]]
        for _ in range(2):
            issues = []
            self.assertFalse(send_setup_notification(
                target, "agent_vm", "vm.example", True, delivery_issues=issues,
            ))
            self.assertEqual(len(received), 1)
            self.assertEqual(len(issues), 1)
            self.assertFalse(issues[0].warning)
            self.assertIn("fingerprint changed", issues[0].summary)
        self.assertTrue(send_setup_notification(target, "agent_vm", "vm.example", True, ca_file=crt2))
        self.assertEqual(len(received), 2)
        server._tls_ctx.load_cert_chain(crt1, key1)
        self.assertTrue(send_setup_notification(target, "agent_vm", "vm.example", True))

    def test_damaged_trust_store_does_not_enroll_again(self):
        crt, key = self._make_self_signed(
            "unrecorded",
            ["-days", "365", "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1"],
        )
        _server, port, received = self._start_https_server(crt, key)
        path = self.tmpdir / "trust" / "observed-self-signed.json"
        path.parent.mkdir()
        path.write_text('{"invalid": {}}')
        issues = []
        self.assertFalse(send_setup_notification(
            [["webhook", f"https://127.0.0.1:{port}/hook"]], "agent_vm", "vm.example", True,
            delivery_issues=issues,
        ))
        self.assertEqual(received, [])
        self.assertIn("could not verify or save", issues[0].summary)
        self.assertEqual(path.read_text(), '{"invalid": {}}')

    def test_self_signed_expiring_soon_delivers_and_warns(self):
        crt, key = self._make_self_signed(
            "soon",
            ["-days", "5", "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1"],
        )
        _server, port, received = self._start_https_server(crt, key)
        issues = []
        self.assertTrue(send_setup_notification(
            [["webhook", f"https://127.0.0.1:{port}/api/webhook/hook"]],
            "agent_vm", "vm.example", True, delivery_issues=issues,
        ))
        self.assertEqual(len(received), 1)
        self.assertEqual(len(issues), 1)
        self.assertTrue(issues[0].warning)
        self.assertIn("expires soon", issues[0].summary)

    def test_private_ca_chain_delivers_and_warns_about_unpinned_chain(self):
        ca_key = str(self.tmpdir / "ca.key")
        ca_crt = str(self.tmpdir / "ca.crt")
        srv_key = str(self.tmpdir / "srv.key")
        srv_csr = str(self.tmpdir / "srv.csr")
        srv_crt = str(self.tmpdir / "srv.crt")
        ext_cnf = self.tmpdir / "ext.cnf"
        fullchain = str(self.tmpdir / "fullchain.crt")
        subprocess.run(
            ["openssl", "req", "-x509", "-nodes", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
             "-days", "365", "-subj", "/CN=Fixture Private CA",
             "-addext", "basicConstraints=critical,CA:TRUE",
             "-addext", "subjectKeyIdentifier=hash",
             "-addext", "keyUsage=critical,keyCertSign,cRLSign", "-keyout", ca_key, "-out", ca_crt],
            check=True, capture_output=True,
        )
        subprocess.run(
            ["openssl", "req", "-new", "-nodes", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
             "-subj", "/CN=127.0.0.1", "-keyout", srv_key, "-out", srv_csr],
            check=True, capture_output=True,
        )
        ext_cnf.write_text(
            "basicConstraints=CA:FALSE\nextendedKeyUsage=serverAuth\nsubjectAltName=IP:127.0.0.1\n"
            "authorityKeyIdentifier=keyid:always\n",
            encoding="utf-8",
        )
        subprocess.run(
            ["openssl", "x509", "-req", "-in", srv_csr, "-CA", ca_crt, "-CAkey", ca_key,
             "-CAcreateserial", "-days", "365", "-extfile", str(ext_cnf), "-out", srv_crt],
            check=True, capture_output=True,
        )
        Path(fullchain).write_text(Path(srv_crt).read_text() + Path(ca_crt).read_text(), encoding="utf-8")
        _server, port, received = self._start_https_server(fullchain, srv_key)
        issues = []
        self.assertTrue(send_setup_notification(
            [["webhook", f"https://127.0.0.1:{port}/api/webhook/hook"]],
            "agent_vm", "vm.example", True, delivery_issues=issues,
        ), issues)
        self.assertEqual(len(received), 1)
        self.assertEqual(len(issues), 1)
        self.assertTrue(issues[0].warning)
        self.assertIn("unpinned private CA chain", issues[0].summary)

        # Replacing the leaf between the probe and POST must stop the
        # request even when both certificates chain to the same authority.
        from lib.notification_trust import verify_self_signed_context

        url = f"https://127.0.0.1:{port}/hook"
        verified = verify_self_signed_context(url)
        subprocess.run(
            ["openssl", "x509", "-req", "-in", srv_csr, "-CA", ca_crt, "-CAkey", ca_key,
             "-set_serial", "42", "-days", "366", "-extfile", str(ext_cnf), "-out", srv_crt],
            check=True, capture_output=True,
        )
        Path(fullchain).write_text(Path(srv_crt).read_text() + Path(ca_crt).read_text())
        _server._tls_ctx.load_cert_chain(fullchain, srv_key)
        with self.assertRaises(URLError) as error:
            _open_webhook_request(urllib.request.Request(url, data=b"{}"), panel_tls=verified.context)
        self.assertIsInstance(error.exception.reason, ssl.SSLCertVerificationError)
        self.assertEqual(len(received), 1)

    def test_non_private_host_detection_and_warning(self):
        from lib import notification_trust as trust

        self.assertTrue(trust._is_private_or_local_host("192.168.0.64"))
        self.assertTrue(trust._is_private_or_local_host("10.0.0.5"))
        self.assertTrue(trust._is_private_or_local_host("100.64.0.10"))
        self.assertTrue(trust._is_private_or_local_host("127.0.0.1"))
        self.assertTrue(trust._is_private_or_local_host("homeassistant.local"))
        self.assertTrue(trust._is_private_or_local_host("panel.lan"))
        self.assertFalse(trust._is_private_or_local_host("hooks.example.com"))
        self.assertFalse(trust._is_private_or_local_host("203.0.113.10"))

        crt, key = self._make_self_signed(
            "pub",
            ["-days", "365", "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1"],
        )
        _server, port, _received = self._start_https_server(crt, key)
        with patch.object(trust, "_is_private_or_local_host", return_value=False):
            result = trust.verify_self_signed_context(f"https://127.0.0.1:{port}/hook")
        self.assertEqual(len(result.warnings), 1)
        self.assertIn("non-private address", result.warnings[0].summary)

    def test_lan_panel_falls_back_to_self_signed_when_port_8442_is_unavailable(self):
        from lib import notification_trust as trust

        token = "x" * 43
        url = f"https://192.168.0.44/api/v1/notifications#{token}"
        pin_path = self.tmpdir / "lan" / "pin.json"
        self_signed_err = ssl.SSLCertVerificationError(1, "self-signed")
        self_signed_err.verify_code = 18
        with patch.object(trust, "_lan_pin_path", return_value=(pin_path, os.geteuid())), \
                patch.object(trust.http.client, "HTTPSConnection") as peer, \
                patch.object(trust, "_download", side_effect=trust.PanelTrustError("port 8442 refused")):
            peer.return_value.connect.side_effect = self_signed_err
            self.assertIsNone(trust.lan_panel_context(url, enroll=True, automatic=True))

    def test_lan_panel_reports_port_8442_error_for_untrusted_non_self_signed_ca(self):
        from lib import notification_trust as trust

        token = "x" * 43
        url = f"https://192.168.0.44/api/v1/notifications#{token}"
        pin_path = self.tmpdir / "lan" / "pin.json"
        unknown_ca = ssl.SSLCertVerificationError(1, "unknown issuer")
        unknown_ca.verify_code = 20
        issues = []
        with patch.object(trust, "_lan_pin_path", return_value=(pin_path, os.geteuid())), \
                patch.object(trust.http.client, "HTTPSConnection") as peer, \
                patch.object(trust.http.client, "HTTPConnection") as ca_conn:
            peer.return_value.connect.side_effect = unknown_ca
            ca_conn.return_value.request.side_effect = ConnectionRefusedError(111, "Connection refused")
            ok = send_setup_notification([["webhook", url]], "agent_vm", "vm.example", True, delivery_issues=issues)
        self.assertFalse(ok)
        self.assertEqual(len(issues), 1)
        self.assertIn("http://192.168.0.44:8442/basaltwater-ca.crt", issues[0].summary)
        self.assertIn("ConnectionRefusedError", issues[0].summary)
        self.assertIn("--notification-ca-file", issues[0].guidance)
        self.assertNotIn(token, issues[0].summary + issues[0].guidance)

    def test_contextual_delivery_issues_cover_http_connection_and_internal_errors(self):
        token = "p" * 43
        panel = NotificationConfig("webhook", f"https://192.168.0.44/api/v1/notifications#{token}")
        hook = NotificationConfig("webhook", "http://192.168.0.64:8123/api/webhook/secret_id")
        event = Notification("Test", "setup", "good", "ok")

        cases = (
            (panel, HTTPError("https://192.168.0.44/api/v1/notifications", 401, "secret", Message(), None),
             "HTTP 401 (Unauthorized)", "bearer token"),
            (hook, HTTPError("http://192.168.0.64:8123/api/webhook/secret_id", 404, "secret", Message(), None),
             "HTTP 404 (Not Found)", "webhook receiver"),
            (hook, HTTPError("http://192.168.0.64:8123/api/webhook/secret_id", 302, "secret", Message(), None),
             "HTTP 302 (Found)", "redirect"),
            (hook, URLError(ConnectionRefusedError(111, "Connection refused")),
             "ConnectionRefusedError: Connection refused", "listening on that port"),
            (hook, AttributeError("internal secret_id"),
             "unexpected internal sender error (AttributeError)", "internal Basaltwater error"),
        )
        for cfg, exc, expected_summary, expected_guidance in cases:
            with self.subTest(expected=expected_summary), \
                    patch("lib.notifications._panel_context_for_target", return_value=None), \
                    patch("lib.notifications._open_webhook_request", side_effect=exc):
                issues = []
                sender = NotificationSender([cfg], delivery_issues=issues)
                self.assertFalse(sender.send(event))
                self.assertEqual(len(issues), 1)
                self.assertIn(expected_summary, issues[0].summary)
                self.assertIn(expected_guidance, issues[0].guidance)
                self.assertNotIn("secret_id", issues[0].summary + issues[0].guidance)
                self.assertNotIn(token, issues[0].summary + issues[0].guidance)

    def test_notify_cli_probe_reports_self_signed_verification(self):
        from lib import notification_cli as cli

        crt, key = self._make_self_signed(
            "probe",
            ["-days", "365", "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1"],
        )
        _server, port, _received = self._start_https_server(crt, key)
        target = NotificationConfig("webhook", f"https://127.0.0.1:{port}/api/webhook/secret")
        summary = cli._probe(target)
        self.assertIn("TLS verified (self-signed, sha256:", summary)
        self.assertNotIn("secret", summary)
        self.assertFalse((self.tmpdir / "trust" / "observed-self-signed.json").exists())

    def test_saved_lan_pin_mismatch_stays_hard_certificate_error(self):
        token = "p" * 43
        url = f"https://192.168.0.44/api/v1/notifications#{token}"
        cert_err = ssl.SSLCertVerificationError(1, "unknown issuer")
        cert_err.verify_code = 20
        failures = set()
        issues = []
        with patch("lib.notifications._panel_context_for_target", return_value=ssl.create_default_context()), \
                patch("lib.notifications.has_saved_lan_pin", return_value=True), \
                patch("lib.notifications._open_webhook_request", side_effect=URLError(cert_err)):
            ok = send_setup_notification(
                [["webhook", url]], "agent_vm", "vm.example", True,
                webhook_failures=failures, delivery_issues=issues,
            )
        self.assertFalse(ok)
        self.assertEqual(failures, {WebhookFailure.CERTIFICATE})
        self.assertIn("saved panel CA pin", issues[0].summary)
        self.assertIn("notify trust renew", issues[0].guidance)

    def test_automatic_lan_panel_tls_handshake_error_not_misclassified_as_panel_ca(self):
        from lib import notification_trust as trust

        token = "p" * 43
        url = f"https://192.168.0.44/api/v1/notifications#{token}"
        pin_path = self.tmpdir / "lan" / "pin.json"
        tls_err = ssl.SSLError(1, "wrong version number")
        tls_err.reason = "WRONG_VERSION_NUMBER"
        failures = set()
        issues = []
        with patch.object(trust, "_lan_pin_path", return_value=(pin_path, os.geteuid())), \
                patch.object(trust.http.client, "HTTPSConnection") as peer, \
                patch("lib.notifications._open_webhook_request", side_effect=URLError(tls_err)):
            peer.return_value.connect.side_effect = tls_err
            ok = send_setup_notification(
                [["webhook", url]], "agent_vm", "vm.example", True,
                webhook_failures=failures, delivery_issues=issues,
            )
        self.assertFalse(ok)
        self.assertEqual(failures, {WebhookFailure.TLS})
        self.assertIn("plain HTTP", issues[0].summary)

    def test_expiry_warning_is_preserved_when_post_returns_http_error(self):
        crt, key = self._make_self_signed(
            "soon-error",
            ["-days", "5", "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1"],
        )
        server, port, _received = self._start_https_server(crt, key)
        orig_handler = server.RequestHandlerClass

        class RejectingHandler(orig_handler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                self.send_response(404)
                self.end_headers()

        server.RequestHandlerClass = RejectingHandler
        issues = []
        ok = send_setup_notification(
            [["webhook", f"https://127.0.0.1:{port}/api/webhook/hook"]],
            "agent_vm", "vm.example", True, delivery_issues=issues,
        )
        self.assertFalse(ok)
        warnings = [item for item in issues if item.warning]
        failures = [item for item in issues if not item.warning]
        self.assertEqual(len(warnings), 1)
        self.assertIn("expires soon", warnings[0].summary)
        self.assertEqual(len(failures), 1)
        self.assertIn("HTTP 404 (Not Found)", failures[0].summary)


if __name__ == '__main__':
    unittest.main()
