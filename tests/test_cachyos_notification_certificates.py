"""Certificate trust management remains offline except for explicit renewal."""

from __future__ import annotations

import hashlib
from pathlib import Path
import unittest
from unittest.mock import patch

from lib.notification_certificates import describe_trust, renew_trust
from lib.notification_trust import CA_SUFFIX, PanelTrustError
from lib.notifications import NotificationConfig


TOKEN = "a" * 40
TARGET = f"https://panel.example/api/v1/notifications#{TOKEN}{CA_SUFFIX}{'0' * 64}"


class NotificationCertificateTests(unittest.TestCase):
    def test_describe_missing_cache_is_offline_and_redacts_token(self):
        config = NotificationConfig(type="webhook", target=TARGET)
        with patch("lib.notification_certificates.read_json_file", side_effect=FileNotFoundError), \
             patch("lib.notification_certificates._download") as download:
            description = describe_trust(config)
        download.assert_not_called()
        self.assertIn("certificate is not cached", description)
        self.assertNotIn(TOKEN, description)

    def test_describe_automatic_lan_target_reads_saved_pin_offline(self):
        config = NotificationConfig(
            type="webhook", target=f"https://192.168.1.20/api/v1/notifications#{TOKEN}"
        )
        self.assertTrue(config.auto_enroll)
        with patch("lib.notification_certificates._lan_pin_path", return_value=(Path("/tmp/pin"), 1000)), \
             patch("lib.notification_certificates._read_lan_pin"), \
             patch("lib.notification_certificates.read_json_file", return_value={"certificate": "PEM"}), \
             patch("lib.notification_certificates._certificate_info", return_value=["fingerprint abc; expiry 2030"]), \
             patch("lib.notification_certificates._download") as download:
            description = describe_trust(config)
        download.assert_not_called()
        self.assertIn("saved LAN pin", description)
        self.assertIn("fingerprint abc", description)
        self.assertNotIn(TOKEN, description)

        with patch("lib.notification_certificates._lan_pin_path", return_value=(Path("/tmp/missing"), 1000)), \
             patch("lib.notification_certificates._read_lan_pin", side_effect=FileNotFoundError), \
             patch("lib.notification_certificates.read_observed_self_signed_fingerprint", return_value="cd" * 32), \
             patch("lib.notification_certificates._download") as download:
            fallback_desc = describe_trust(config)
        download.assert_not_called()
        self.assertIn("observed self-signed fingerprint " + "cd" * 32, fallback_desc)
        self.assertNotIn(TOKEN, fallback_desc)

    def test_describe_explicit_ca_file_and_ordinary_https_policy(self):
        ca = NotificationConfig(type="webhook", target="https://hooks.example.net/events", ca_file="/secret/ca.pem")
        strict = NotificationConfig(type="webhook", target="https://hooks.example.net/events", strict_https=True)
        unverified = NotificationConfig(type="webhook", target="https://hooks.example.net/events", strict_https=False)
        with patch("lib.notification_certificates.read_regular_file", return_value=b"PEM"), \
             patch("lib.notification_certificates._certificate_info", return_value=["fingerprint abc; expiry 2030"]):
            configured = describe_trust(ca)
        self.assertIn("configured CA file", configured)
        self.assertIn("fingerprint abc", configured)
        self.assertIn("strict system certificate store", describe_trust(strict))
        self.assertIn("verification disabled", describe_trust(unverified))

    def test_renew_verifies_hash_and_listener_before_returning_rotated_target(self):
        pem = "CA CERTIFICATE PEM"
        digest = hashlib.sha256(pem.encode("ascii")).hexdigest()
        config = NotificationConfig(type="webhook", target=TARGET)
        peer = type("Peer", (), {"connect": lambda self: None, "close": lambda self: None})()
        with patch("lib.notification_certificates._download", return_value=pem.encode("ascii")), \
             patch("lib.notification_certificates._context", return_value=object()), \
             patch("lib.notification_certificates.http.client.HTTPSConnection", return_value=peer), \
             patch("lib.notification_certificates.write_json_atomic") as write_cache:
            result = renew_trust(config, digest)
        self.assertTrue(result.endswith(TOKEN + CA_SUFFIX + digest))
        write_cache.assert_called_once()

    def test_renew_rejects_mismatched_hash_before_listener_check(self):
        config = NotificationConfig(type="webhook", target=TARGET)
        with patch("lib.notification_certificates._download", return_value=b"different"), \
             patch("lib.notification_certificates.http.client.HTTPSConnection") as peer:
            with self.assertRaises(PanelTrustError):
                renew_trust(config, "1" * 64)
        peer.assert_not_called()

    def test_non_panel_https_target_describes_system_trust(self):
        config = NotificationConfig(type="webhook", target="https://hooks.example.net/events")
        with patch("lib.notification_certificates.read_observed_self_signed_fingerprint", return_value=None):
            description = describe_trust(config)
        self.assertIn("system certificate store", description)
        self.assertIn("self-signed", description)
        with patch("lib.notification_certificates.read_observed_self_signed_fingerprint", return_value="ab" * 32):
            observed_desc = describe_trust(config)
        self.assertIn("observed self-signed fingerprint " + "ab" * 32, observed_desc)
        with self.assertRaises(ValueError):
            renew_trust(config, "1" * 64)


if __name__ == "__main__":
    unittest.main()
