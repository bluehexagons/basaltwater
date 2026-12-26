"""Fixed Headscale portal boundary and one-use, process-local registration input."""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import stat
import time

from lib.atomic_io import read_json_file
from lib.validation import validate_no_control_characters

BINARY = "/usr/bin/headscale"
UNIT = "/lib/systemd/system/headscale.service"
SOCKET = "/run/headscale/headscale.sock"
TTL = 300
# The ending of an Auth ID that a person types and a reviewer compares.
CODE_LENGTH = 6
FIELDS = {"users_create": {"name"}, "users_delete": {"id"}, "register": {"user", "token", "code"},
          "node_expire": {"id"}, "node_delete": {"id"}}
ACCESS = {
    "personal": "Personal devices can reach every enrolled system. Machines start no connections.",
    "shared": "Every enrolled system can reach every other.",
    "custom": "Your own access policy decides what each system can reach.",
}


def managed_installed() -> bool:
    """Root installer observation; never widen access to the private manifest."""
    from lib.headscale.server import ServerPaths, load_manifest

    try:
        return (os.geteuid() == 0 and load_manifest(ServerPaths()) is not None and os.path.isfile(BINARY)
                and any(os.path.isfile(path) for path in (UNIT, "/usr/lib/systemd/system/headscale.service",
                                                         "/etc/systemd/system/headscale.service")))
    except (OSError, ValueError, RuntimeError):
        return False


def require_installed() -> None:
    from lib.privilege_policy import protected_path

    protected_path("/etc/basaltwater/web-panel/config.json")
    protected_path(BINARY)
    panel = read_json_file("/etc/basaltwater/web-panel/config.json", max_bytes=256 * 1024)
    if (panel.get("system_type") == "server_proxmox"
            or panel.get("features", {}).get("managed_headscale") is not True
            or not managed_installed() or os.path.islink(SOCKET)
            or not stat.S_ISSOCK(os.stat(SOCKET).st_mode)):
        raise PermissionError("Managed Headscale administration is unavailable")


def validate_action(parameters: object) -> dict:
    if (not isinstance(parameters, dict) or not isinstance(parameters.get("action"), str)
            or parameters["action"] not in FIELDS):
        raise ValueError("Invalid Headscale action")
    action = parameters["action"]
    if set(parameters) != {"action", *FIELDS[action]}:
        raise ValueError("Invalid Headscale fields")
    for key, value in parameters.items():
        if not isinstance(value, str) or not 1 <= len(value) <= 128:
            raise ValueError("Invalid Headscale value")
        validate_no_control_characters(value, "Headscale value")
        pattern = (r"[a-f0-9]{32}" if key == "token" else rf"[A-Za-z0-9_-]{{{CODE_LENGTH}}}" if key == "code" else
                   r"[0-9]{1,20}" if key in {"id", "user"} else r"[A-Za-z0-9][A-Za-z0-9_.@+-]{0,127}")
        if not re.fullmatch(pattern, value):
            raise ValueError("Invalid Headscale value")
    return dict(parameters)


def verified_admin():
    """Return the native adapter after it checked the running server."""
    from lib.headscale.admin import NativeAdmin

    adapter = NativeAdmin()
    adapter.verify()
    return adapter


def review(parameters: dict) -> tuple[str, str]:
    """Return the running endpoint and the exact effect, for a durable approval.

    The broker rebuilds both before it acts, so a renamed or removed subject
    invalidates the approval.
    """
    from lib.headscale.access import inspect_access

    action = parameters["action"]
    try:
        admin = verified_admin()
        if action == "users_create":
            subject = parameters["name"]
        else:
            identity = parameters["user" if action == "register" else "id"]
            people = action in {"register", "users_delete"}
            records = admin.users() if people else admin.nodes()
            subject = next(record["name" if people else "hostname"] for record in records if record["id"] == identity)
            subject = subject if action == "register" else f"{subject} (ID {identity})"
        network = admin.endpoint.removeprefix("https://")
        effect = {
            "users_create": f"Create the person {subject} on {network}. Their devices still need approval.",
            "users_delete": f"Delete the person {subject} from {network}.",
            "register": (f"Add the device with the code {parameters.get('code')} to {network} for {subject}. "
                         f"{ACCESS[inspect_access(admin)['mode']]} Approve only if you read this code on the device "
                         "itself. The request ends after five minutes and runs once."),
            "node_expire": f"Sign out {subject} on {network}. It needs a new approval to connect again.",
            "node_delete": f"Remove {subject} from {network}. It loses access and must join again.",
        }[action]
        return admin.endpoint, effect
    except Exception:
        raise ValueError("Managed Headscale endpoint or subject unavailable") from None


def native(action: str, parameters: dict, *, expected_endpoint: str | None = None) -> dict:
    """Lazy integration contract; no subprocess argv or native error text escapes."""
    try:
        from lib.headscale.admin import execute_admin_action

        options = {} if expected_endpoint is None else {"expected_endpoint": expected_endpoint}
        result = execute_admin_action(action, parameters, **options)
        if not isinstance(result, dict):
            raise ValueError("Invalid native response")
        return result
    except Exception:
        raise RuntimeError("Headscale operation was not confirmed; inspect native state") from None


def pending_device(code: object) -> str:
    """Return the waiting device's Auth ID; each error tells what to try next."""
    from lib.headscale.pending import match_pending

    try:
        auth_id, reason = match_pending(code)
    except (OSError, RuntimeError):
        raise ValueError("Waiting devices could not be read on the server. Paste the whole command instead") from None
    if auth_id is None:
        raise ValueError("Several waiting devices match. Enter more characters" if reason == "ambiguous" else
                         "No device is waiting with this code. Codes expire after 15 minutes. Reload the sign-in page "
                         "on the device and enter the new code")
    return auth_id


def snapshot() -> dict:
    """Allowlist typed native output; never export credentials."""
    from lib.headscale.status import server_status

    try:
        admin = verified_admin()
        inventory = {"users": admin.users(), "nodes": admin.nodes()}
    except Exception:
        raise RuntimeError("Headscale inventory unavailable") from None
    try:
        # The control name is public; the report holds display text only.
        result: dict = {"server": {**server_status(admin), "base_domain": admin.config["dns"]["base_domain"]}}
    except Exception:
        result = {"server": None}
    for collection, records in inventory.items():
        if not isinstance(records, list) or len(records) > 200:
            raise ValueError("Headscale inventory exceeds portal limit")
        result[collection] = []
        for record in records:
            if not isinstance(record, dict):
                raise ValueError("Invalid Headscale inventory")
            safe = {}
            for key in (("id", "name") if collection == "users" else
                        ("id", "node_id", "hostname", "given_name", "addresses", "tags", "user_id", "online", "expiry")):
                value = record.get(key)
                if key in {"addresses", "tags"}:
                    if not isinstance(value, list) or len(value) > 32 or any(not isinstance(v, str) or len(v) > 128 for v in value):
                        raise ValueError("Invalid Headscale inventory")
                elif key == "online":
                    if type(value) is not bool:
                        raise ValueError("Invalid Headscale inventory")
                elif value is not None and (not isinstance(value, str) or len(value) > 256):
                    raise ValueError("Invalid Headscale inventory")
                safe[key] = value
            result[collection].append(safe)
    return result


class TransientRegistrations:
    """Secrets cannot survive restart or be rebound to another durable review."""

    def __init__(self) -> None:
        self.entries: dict[str, tuple] = {}
        self.seen: set[bytes] = set()

    def capture(self, uid: int, user: str, auth_id: object) -> str:
        if not isinstance(auth_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,256}", auth_id):
            raise ValueError("Invalid native Auth ID")
        fingerprint = hashlib.sha256(auth_id.encode()).digest()
        if fingerprint in self.seen or len(self.seen) >= 4096:
            raise ValueError("This device was already submitted once. Reload the sign-in page on the device for a new code")
        self.seen.add(fingerprint)
        token = secrets.token_hex(16)
        self.entries[token] = (uid, user, auth_id, time.monotonic() + TTL, None)
        return token

    def bind(self, token: str, request: dict) -> None:
        uid, user, secret, expires, _ = self.entries[token]
        self.entries[token] = (uid, user, secret, expires, (request["id"], request["digest"]))

    def discard(self, token: str) -> None:
        self.entries.pop(token, None)

    def consume(self, request: dict) -> str:
        parameters = request["plan"]["parameters"]
        entry = self.entries.pop(parameters["token"], None)
        if (entry is None or entry[0] != request["uid"] or entry[1] != parameters["user"]
                or entry[3] <= time.monotonic() or entry[4] != (request["id"], request["digest"])):
            raise ValueError("Registration expired or unavailable; verify a fresh native request")
        return entry[2]
