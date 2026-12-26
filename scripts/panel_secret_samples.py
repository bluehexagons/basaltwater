"""A disposable secret store for panel development, with fictional entries and no host access."""

from __future__ import annotations

from pathlib import Path
import time
import uuid

from common.service_tools.privilege_secrets import LeaseRunner, SecretService
from lib.privilege_client import PrivilegeRequestRejected
from lib.privilege_policy import digest
from lib.process_holder import Holder
from lib.secret_store import SecretError, SecretStore, UseLog, encode
from scripts.panel_approval_samples import POLICY

SECRET_POLICY = {**POLICY, "origin": "https://127.0.0.1:8765"}
THREAD = Holder("t3:sample-thread", "claude (T3 thread sample-one)", "sample")
OTHER = Holder("t3:sample-other", "codex (T3 thread sample-two)", "sample")
DAY = 86400
KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nsample-key-with-no-meaning\n-----END OPENSSH PRIVATE KEY-----\n"
PUBLIC_KEY = "ssh-ed25519 AAAASAMPLEKEYWITHNOMEANING sample"
GROUPS = (("example-lab", "Test machines in the back room", "guarded"),
          ("publishing", "Stores and registries that releases go to", "strict"))
# name, kind, days since used, options
ENTRIES = (
    ("cloud/billing-console", "login", None, {"level": "private", "description": "Hosting account that holds the payment card",
     "attributes": {"url": "https://console.cloud.example/billing", "username": "owner@example.com"}}),
    ("example-lab/admin-key", "ssh-key", 0.02, {"group": "example-lab", "description": "Administrator on every lab machine",
     "attributes": {"username": "admin", "hosts": ["lab-one.example", "lab-two.example", "lab-three.example"], "public_key": PUBLIC_KEY}}),
    ("example-lab/certificate-authority", "ssh-ca", 6, {"group": "example-lab", "level": "strict", "limit": 900,
     "description": "Signs short-lived logins for the lab", "attributes": {"principals": ["admin", "deploy"], "public_key": PUBLIC_KEY}}),
    ("example-lab/router", "login", 21, {"group": "example-lab", "totp": True, "notes": True, "description": "Router web interface",
     "attributes": {"url": "https://router.lab.example", "username": "admin"}}),
    ("example-lab/wiki", "login", 0.4, {"group": "example-lab", "level": "open", "description": "Read-only account for looking up lab notes",
     "attributes": {"url": "https://wiki.lab.example", "username": "reader"}}),
    ("example/dns-token", "value", 2, {"lifetime": 4 * DAY, "description": "Edits DNS records for example.com",
     "attributes": {"url": "https://dns.example/api"}}),
    ("example/mail-relay", "login", 95, {"description": "Outgoing mail for alerts", "attributes": {"username": "alerts", "url": "smtps://mail.example"}}),
    ("publishing/package-registry", "value", 1, {"group": "publishing", "level": "strict", "description": "Publishes the example package",
     "attributes": {"username": "release-bot", "url": "https://registry.example"}}),
    ("publishing/storefront-build-account-with-a-long-name", "login", None, {"group": "publishing", "level": "strict", "totp": True,
     "description": "Uploads builds to the storefront. Use only from the release workflow, because a login from a new device locks the account for a day.",
     "attributes": {"username": "example-studio-builds", "url": "https://partner.storefront.example/apps/uploads"}}),
    ("agent/antics/preview-login", "login", 0.1, {"level": "open", "description": "Sign-in for the staging preview",
     "attributes": {"url": "https://preview.example", "username": "reviewer"}}),
    ("agent/example/database", "value", 0.3, {"level": "open", "description": "Example application database"}),
    ("agent/example/session-token", "value", 0.05, {"level": "guarded", "description": "Expires with the thread that saved it", "session": True}),
)


class SecretSamples:
    """Run the real secret service on temporary files. Keys never reach an SSH agent."""

    def __init__(self, directory: Path, scenario: str):
        root = directory / "secrets"
        fresh = not root.exists()
        store = SecretStore(str(root), protect=lambda *_arguments, **_options: None)
        self.service = SecretService(
            store, UseLog(str(directory / "use.log")), submit=lambda *_arguments, **_options: {}, policy=lambda: SECRET_POLICY,
            escalation=lambda _uid: "operator can use sudo" if scenario == "degraded" else None,
            running=lambda _key: True, leases=LeaseRunner(run=lambda *_arguments, **_options: None, runtime=str(directory)), runtime=None)
        if fresh and scenario != "empty":
            self.seed(store, ENTRIES[:1] if scenario == "minimal" else ENTRIES)
        if scenario == "full" and store.members("example-lab"):
            # Access lives in memory, so every reload starts with the same one.
            self.approve(self.request("example-lab", OTHER, "Check disk health"), actor="developer")

    def requests(self) -> list[dict]:
        """Requests that wait for a decision when a scenario starts."""
        return [self.request("example-lab", THREAD, "Upgrade the lab machines and restart the ones that need it"),
                self.request("publishing/package-registry", OTHER, "Publish version 2.4.0", seconds=1800)]

    def seed(self, store: SecretStore, entries: tuple) -> None:
        now = int(time.time())
        for name, description, level in GROUPS:
            store.save_group(name, description, level)
        for name, kind, used, options in entries:
            options = dict(options)
            agent = name.startswith("agent/")
            primary = {"login": "password", "value": "value"}.get(kind, "private_key")
            secret = {primary: encode(KEY if primary == "private_key" else "sample-" + name.replace("/", "-"))}
            if options.pop("totp", False):
                secret["totp"] = encode("GEZDGNBVGY3TQOJQ")
            if options.pop("notes", False):
                secret["notes"] = encode("Recovery codes\nsample-code-one\nsample-code-two")
            session = {"key": THREAD.key, "seen": now} if options.pop("session", False) else None
            entry = store.create(name, kind, secret, {"key": THREAD.key, "label": THREAD.label} if agent else {"key": "", "label": "developer"},
                                 session=session, **options)
            self.service.log.add("saved" if agent else "added", name, THREAD.label if agent else "developer")
            if used is not None:
                entry["used"] = now - int(used * DAY)
                store._write(entry)
                self.service.log.add(*{"ssh-key": ("sign", name, THREAD.label), "ssh-ca": ("certify", name, THREAD.label)}.get(
                    kind, ("read", name, THREAD.label)), **({"field": primary} if kind in {"login", "value"} else {"seconds": 1800}))
        if len(entries) == len(ENTRIES):
            wiki = store.named("example-lab/wiki")
            store.update(wiki["id"], secret={"password": encode("sample-newer-password")})
            old = store.create("example/retired-server", "login", {"password": encode("sample-retired")}, {"key": "", "label": "developer"},
                               description="Replaced by lab-two")
            store.archive(old["id"], by="developer", reason="Archived by the owner")

    def request(self, name: str, holder: Holder, reason: str, *, seconds: int = 8 * 3600) -> dict:
        group = name in self.service.store.groups
        parameters = {"target": "group" if group else "entry", "name": name, "seconds": seconds, "scope": "thread",
                      "holder": {"key": holder.key, "label": holder.label}}
        plan = self.service.plan(SECRET_POLICY, SECRET_POLICY["requester_uid"], "secret.grant", parameters)
        now = time.time()
        return {"id": uuid.uuid5(uuid.NAMESPACE_URL, holder.key + name).hex, "digest": digest(plan), "state": "pending", "action": "secret.grant",
                "created": now, "expires": now + 3600, "plan": plan, "reason": reason, "execution": None}

    def approve(self, request: dict, *, actor: str) -> None:
        self.service.apply({**request, "actor": actor})

    def exchange(self, message: dict) -> dict:
        """Answer a Secrets page as the broker would, including how it reports a refusal."""
        try:
            return self.service.owner_call(message["actor"], message["call"], message["arguments"])
        except SecretError as exc:
            raise PrivilegeRequestRejected(str(exc)) from None
