"""Public certificates for enrolled machines, with a real OpenSSL authority stand-in."""

from __future__ import annotations

import contextlib
import io
import os
from pathlib import Path
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from common.service_tools import headscale_certificates as renewal, headscale_management as management
from lib.headscale import certificate_issuer as issuer, machine_certificate as machine
from lib.headscale.public_dns import PublicDNSError
from web import headscale_certificate_steps as steps

NAME, OTHER = "agent-1.mesh.example.com", "vpn.example.com"
URL = "https://vpn.example.com"
DAY = 86400


def openssl(*arguments: object) -> str:
    return subprocess.run(["openssl", *map(str, arguments)], check=True, capture_output=True, text=True, timeout=30).stdout


class Authority:
    """Signs requests like a public authority, for a chosen lifetime."""

    def __init__(self, root: Path) -> None:
        self.root, self.certificate, self.key = root, root / "ca.pem", root / "ca.key"
        openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-days", 3650,
                "-subj", "/CN=Example Authority", "-keyout", self.key, "-out", self.certificate)

    def sign(self, request: Path, *, days: int = 90) -> str:
        return openssl("x509", "-req", "-in", request, "-CA", self.certificate, "-CAkey", self.key,
                       "-days", days, "-copy_extensions", "copy") + self.certificate.read_text()


class CertificateCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.authority = Authority(Path(cls.enterClassContext(tempfile.TemporaryDirectory())))

    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root.chmod(0o755)
        self.directory, self.credentials = self.root / "published", self.root / "credentials.ini"
        self.directory.mkdir(mode=0o755)
        self.credentials.write_text("dns_cloudflare_api_token = " + "t" * 40 + "\n")
        self.credentials.chmod(0o600)
        self.now = time.time()
        self.enterContext(patch.dict(os.environ, SSL_CERT_FILE=str(self.authority.certificate)))
        self.enterContext(patch("lib.headscale.server.os.fchown"))
        self.enterContext(patch.object(machine, "ROOT", self.root / "machine"))
        self.enterContext(patch.object(machine.client, "magic_dns_name", side_effect=lambda: self.name))
        self.enterContext(patch.object(machine.client, "read_binding", side_effect=lambda: {"url": URL}))
        self.enterContext(patch.object(issuer, "resource_lock", side_effect=lambda *a, **k: contextlib.nullcontext()))
        self.zone = self.enterContext(patch.object(issuer, "find_zone"))
        self.certbot = self.enterContext(patch.object(issuer, "run", side_effect=self.issue_with_certbot))
        self.services = self.enterContext(patch.object(machine, "run", side_effect=self.run_on_machine))
        self.name, self.days, self.nginx = NAME, 90, 0

    def run_on_machine(self, command, **options):
        if command[0] == "openssl":
            return subprocess.run(command, capture_output=True, text=True, timeout=30)
        return SimpleNamespace(returncode=self.nginx, stdout="")

    def issue_with_certbot(self, command, **options):
        value = dict(zip(command, command[1:]))
        chain = Path(value["--fullchain-path"])
        chain.write_text(self.authority.sign(Path(value["--csr"]), days=self.days))
        chain.chmod(0o644)  # As Certbot does, whatever the caller's umask.
        return SimpleNamespace(returncode=0)

    def issue(self, request: str | None = None) -> str:
        return issuer.issue(NAME, request or machine.prepare(NAME), now=self.now,
                            directory=self.directory, credentials=self.credentials)

    def renew(self, names, *, days_later: float = 0) -> dict[str, str]:
        return issuer.renew(names, now=self.now + days_later * DAY, directory=self.directory, credentials=self.credentials)

    def reloads(self) -> int:
        return sum(call.args[0] == ["systemctl", "reload", "nginx"] for call in self.services.call_args_list)


class RequestTests(CertificateCase):
    def request(self, extensions: str, subject: str = "/", *, key: str = "ec") -> str:
        settings = self.root / "request.cnf"
        settings.write_text(f"[req]\ndistinguished_name=dn\nreq_extensions=ext\nprompt=no\n[dn]\n[ext]\n{extensions}\n")
        algorithm = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256"] if key == "ec" else ["-newkey", "rsa:2048"]
        return openssl("req", "-new", *algorithm, "-nodes", "-subj", subject, "-config", settings, "-keyout", self.root / "key")

    def test_a_machine_can_only_ask_for_its_own_name(self) -> None:
        own = f"subjectAltName=DNS:{NAME}"
        self.assertTrue(machine.request_is_for(self.request(own), NAME))
        for description, request in {
            "another name": self.request(f"subjectAltName=DNS:{OTHER}"),
            "a wildcard": self.request("subjectAltName=DNS:*.example.com"),
            "a second name": self.request(f"{own},DNS:{OTHER}"),
            "a first name": self.request(f"subjectAltName=DNS:{OTHER},DNS:{NAME}"),
            "an address": self.request(f"{own},IP:192.0.2.1"),
            "a common name": self.request(own, f"/CN={OTHER}"),
            "another extension": self.request(own + "\nbasicConstraints=CA:TRUE"),
            "another key type": self.request(own, key="rsa"),
            "a second request": self.request(own) + self.request(f"subjectAltName=DNS:{OTHER}"),
            "no request": "",
        }.items():
            with self.subTest(description):
                self.assertFalse(machine.request_is_for(request, NAME))
                with self.assertRaisesRegex(issuer.IssueError, "not only its own"):
                    self.issue(request or "nothing")
        self.assertEqual([], list(self.directory.iterdir()))
        self.certbot.assert_not_called()

    def test_the_key_is_private_and_kept(self) -> None:
        request = machine.prepare(NAME)
        self.assertEqual(request, machine.prepare(NAME))
        self.assertEqual({0o600}, {path.stat().st_mode & 0o777 for path in (machine.ROOT / NAME).iterdir()})
        self.assertEqual(0o700, (machine.ROOT / NAME).stat().st_mode & 0o777)
        machine.withdraw(NAME)
        self.assertNotEqual(request, machine.prepare(NAME))
        self.assertEqual([NAME], [path.name for path in machine.ROOT.iterdir()])
        for name in ("../escape", "", "a b"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                machine.prepare(name)


class MachineTests(CertificateCase):
    def response(self, chain: str | Exception):
        reply = io.BytesIO(chain.encode()) if isinstance(chain, str) else None
        return patch.object(machine, "open_direct", side_effect=[reply] if reply else chain)

    def test_the_certificate_is_served_once_it_is_installed(self) -> None:
        self.assertIsNone(machine.installed())
        chain = self.issue()
        self.assertIsNone(machine.installed())
        self.assertTrue(machine.install(NAME, chain))
        self.assertEqual({"name": NAME, "certificate": str(machine.ROOT / NAME / "fullchain.pem"),
                          "certificate_key": str(machine.ROOT / NAME / "server.key")}, machine.installed())
        self.assertFalse(machine.install(NAME, chain))
        self.assertEqual(1, self.reloads())
        self.name = "renamed.mesh.example.com"
        self.assertIsNone(machine.installed())
        self.name = NAME
        machine.withdraw(NAME)
        self.assertIsNone(machine.installed())
        self.assertTrue((machine.ROOT / NAME / "fullchain.pem").is_file(), "Nginx may still name this file")

    def test_a_stopped_nginx_is_left_alone(self) -> None:
        self.nginx = 3
        self.assertTrue(machine.install(NAME, self.issue()))
        self.assertEqual(0, self.reloads())

    def test_an_unusable_chain_never_replaces_the_current_one(self) -> None:
        chain = self.issue()
        machine.install(NAME, chain)
        stored = (machine.ROOT / NAME / "fullchain.pem").read_bytes()
        openssl("req", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-subj", "/",
                "-addext", f"subjectAltName=DNS:{NAME}", "-keyout", self.root / "key", "-out", self.root / "other.csr")
        stranger = Authority(Path(self.enterContext(tempfile.TemporaryDirectory())))
        for message, unusable in {
            "not readable": "<html>Not found</html>",
            "another machine": self.authority.sign(self.root / "other.csr", days=365),
            "not publicly trusted": stranger.sign(machine.ROOT / NAME / "request.csr", days=365),
        }.items():
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                machine.install(NAME, unusable)
        self.assertEqual(stored, (machine.ROOT / NAME / "fullchain.pem").read_bytes())
        self.assertEqual(1, self.reloads())

    def test_collection_fails_only_when_renewal_is_late(self) -> None:
        with self.response(OSError("unused")) as opened:
            self.assertIn("no public certificate", machine.collect(now=self.now))
            opened.assert_not_called()
        chain = self.issue()
        machine.install(NAME, chain)
        with self.response(chain) as opened:
            self.assertIn("current", machine.collect(now=self.now))
        opened.assert_called_once_with(f"{URL}/basaltwater/certificates/{NAME}.pem", timeout=30)
        certificate = machine.read_certificate(machine.ROOT / NAME / "fullchain.pem")
        self.assertIsNotNone(certificate)
        # OpenSSL signs at whole-second precision after the test clock is captured.
        with self.response(OSError("offline")):
            self.assertIn("lasts 88 days", machine.collect(now=certificate.ends - 88.5 * DAY))
        with self.response(OSError("offline")), self.assertRaisesRegex(RuntimeError, "offline"):
            machine.collect(now=self.now + 61 * DAY)
        self.days = 180
        self.assertEqual({NAME: "renewed"}, self.renew([NAME], days_later=61))
        with self.response((self.directory / f"{NAME}.pem").read_text()):
            self.assertIn("renewed", machine.collect(now=self.now + 61 * DAY))
        self.assertEqual(2, self.reloads())


class IssuerTests(CertificateCase):
    def test_a_machine_is_registered_once_and_reuses_its_certificate(self) -> None:
        chain = self.issue()
        self.assertEqual(chain, self.issue())
        self.certbot.assert_called_once()
        command = self.certbot.call_args.args[0]
        self.assertNotIn("-d", command)
        self.assertNotIn("t" * 40, " ".join(command))
        self.assertEqual({0o644}, {path.stat().st_mode & 0o777 for path in self.directory.iterdir()})
        self.assertEqual({NAME: machine.prepare(NAME).encode()}, issuer.saved_requests(self.directory))
        machine.withdraw(NAME)
        self.assertNotEqual(chain, self.issue(), "A machine with a new key needs a new certificate")

    def test_renewal_covers_due_machines_and_forgets_those_that_left(self) -> None:
        self.issue()
        self.assertEqual({}, self.renew([NAME], days_later=59))
        self.assertEqual({}, self.renew(None))
        self.days = 180
        self.assertEqual({NAME: "renewed"}, self.renew(None, days_later=61))
        self.assertEqual({}, self.renew([NAME], days_later=61))
        self.assertEqual({NAME: "removed"}, self.renew([]))
        self.assertEqual([], list(self.directory.iterdir()))

    def test_a_failure_says_what_to_do_and_keeps_the_registration(self) -> None:
        request = machine.prepare(NAME)
        self.zone.side_effect = PublicDNSError("The token cannot edit example.com")
        with self.assertRaisesRegex(issuer.IssueError, "cannot edit"):
            self.issue(request)
        self.certbot.assert_not_called()
        self.zone.side_effect = None
        for outcome in (SimpleNamespace(returncode=1), subprocess.TimeoutExpired("certbot", 240)):
            self.certbot.side_effect = [outcome]
            with self.subTest(outcome=outcome), self.assertRaisesRegex(issuer.IssueError, "letsencrypt.log"):
                self.issue(request)
        self.assertEqual([NAME], issuer.registered(self.directory))
        self.certbot.side_effect = [SimpleNamespace(returncode=1)]
        self.assertIn("failed: ", self.renew([NAME])[NAME])
        self.credentials.unlink()
        self.assertIn("no stored DNS token", self.renew([NAME])[NAME])

    def test_an_untrusted_answer_is_not_published(self) -> None:
        with patch.dict(os.environ, SSL_CERT_FILE="/dev/null", SSL_CERT_DIR=str(self.directory)), \
                self.assertRaisesRegex(issuer.IssueError, "not publicly trusted"):
            self.issue()
        self.assertEqual([f"{NAME}.csr"], [path.name for path in self.directory.iterdir()])


class ControlServerTests(CertificateCase):
    def setUp(self) -> None:
        super().setUp()
        self.nodes = [{"id": "7", "given_name": "agent-1", "tags": ["tag:agent"]},
                      {"id": "8", "given_name": "phone", "tags": []}, {"id": "9", "given_name": "", "tags": ["tag:agent"]}]
        self.adapter = SimpleNamespace(config={"dns": {"base_domain": "mesh.example.com"}}, nodes=lambda: self.nodes,
                                       verify=lambda: None)
        self.enterContext(patch.object(issuer, "DIRECTORY", self.directory))
        self.issued = self.enterContext(patch.object(issuer, "issue", return_value="chain"))

    def test_the_server_chooses_the_name(self) -> None:
        self.assertEqual({"name": NAME, "chain": "chain", "reason": None}, management.certify(self.adapter, "7", "request"))
        self.assertEqual((NAME, "request"), self.issued.call_args.args)
        for node in ("8", "9"):
            with self.subTest(node=node):
                self.assertIn("service tag", management.certify(self.adapter, node, "request")["reason"])
        self.issued.side_effect = issuer.IssueError("No certificate")
        self.assertEqual({"name": NAME, "chain": None, "reason": "No certificate"},
                         management.certify(self.adapter, "7", "request"))
        for node, request in (("10", "request"), ("7", None)):
            with self.subTest(node=node, request=request), self.assertRaises(ValueError):
                management.certify(self.adapter, node, request)

    def test_a_server_without_certificates_says_so(self) -> None:
        self.directory.rmdir()
        self.assertEqual("disabled", management.certify(self.adapter, "7", "request")["reason"])

    def test_the_daily_job_keeps_registrations_while_headscale_is_down(self) -> None:
        with patch.object(renewal, "NativeAdmin", return_value=self.adapter), \
                patch.object(issuer, "renew", return_value={NAME: "failed: no token"}) as renew, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(1, renewal.main())
            self.assertEqual({NAME}, renew.call_args.args[0])
            self.assertIn("no token", output.getvalue())
            self.nodes = None
            self.adapter.verify = unittest.mock.Mock(side_effect=RuntimeError("stopped"))
            renew.return_value = {}
            self.assertEqual(0, renewal.main())
            self.assertIsNone(renew.call_args.args[0])


class ScheduleTests(CertificateCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.object(steps, "DIRECTORY", self.directory))
        self.enterContext(patch.object(steps, "is_dry_run", return_value=False))
        self.enterContext(patch.object(steps, "snapshot_unit_file", return_value=b""))
        self.install = self.enterContext(patch.object(steps, "configure_maintenance_timer", return_value=True))
        self.remove = self.enterContext(patch.object(steps, "remove_units"))

    def test_the_control_server_renews_until_certificates_are_disabled(self) -> None:
        def configure(**values):
            steps.configure_issuer(SimpleNamespace(**{"headscale": True, "headscale_certificates": True, "dry_run": False, **values}))

        for values in ({"headscale_certificates": None}, {"dry_run": True}):
            configure(**values)
        self.install.assert_not_called()
        configure()
        self.assertEqual(steps.ISSUER, self.install.call_args.kwargs["service_name"])
        configure(headscale=False)
        self.remove.assert_called_once_with((f"{steps.ISSUER}.timer", f"{steps.ISSUER}.service"))
        self.assertTrue(self.directory.is_dir(), "Stopping the server keeps its registrations")
        configure(headscale_certificates=False)
        self.assertFalse(self.directory.exists())
        self.install.return_value = False
        with self.assertRaisesRegex(RuntimeError, "not scheduled"):
            configure()

    def test_a_machine_collects_only_a_certificate_it_has(self) -> None:
        config = SimpleNamespace(tailscale=True, dry_run=False)
        steps.configure_collector(config)
        self.install.assert_not_called()
        self.remove.assert_called_once_with((f"{steps.COLLECTOR}.timer", f"{steps.COLLECTOR}.service"))
        machine.install(NAME, self.issue())
        steps.configure_collector(config)
        self.assertEqual(steps.COLLECTOR, self.install.call_args.kwargs["service_name"])
        config.tailscale = False
        steps.configure_collector(config)
        self.assertEqual(2, self.remove.call_count)


if __name__ == "__main__":
    unittest.main()
