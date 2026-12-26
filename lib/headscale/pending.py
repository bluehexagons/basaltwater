"""Approve a waiting device from the short code its sign-in page shows.

Headscale cannot list devices that wait for approval. Nginx sends the Auth ID of
each opened sign-in page to the journal instead. Headscale forgets an Auth ID
after 15 minutes, and approving one needs root on this server.
"""

from __future__ import annotations

import re

from lib.headscale.admin import AdminError, NativeAdmin, execute_admin_action
from lib.headscale.client import native
from lib.headscale.server import PENDING_LOG_TAG

AUTH_ID = re.compile(r"hskey-authreq-[A-Za-z0-9_-]{24}")
CODE_LENGTH = 6


def validate_code(value: object) -> str:
    """Return a full Auth ID found in pasted text, or a typed ending of one."""
    text = value.strip() if isinstance(value, str) and len(value) <= 1024 else ""
    pasted = AUTH_ID.search(text)
    if pasted:
        return pasted.group()
    if not re.fullmatch(rf"[A-Za-z0-9_-]{{{CODE_LENGTH},24}}", text):
        raise ValueError(f"Enter at least the last {CODE_LENGTH} characters of the Auth ID, or paste the whole command")
    return text


def pending_auth_ids() -> list[str]:
    """Auth IDs of sign-in pages opened while they could still be valid."""
    output = native(["/usr/bin/journalctl", "--quiet", "--no-pager", "--output=cat", "--since=-15min",
                     "--unit=nginx.service", "--identifier=" + PENDING_LOG_TAG], limit=8 * 1024 * 1024)
    return list(dict.fromkeys(line for line in output.splitlines() if AUTH_ID.fullmatch(line)))


def approve_pending(admin: NativeAdmin, code: str, user: str | None) -> dict:
    """Approve one exact match; explain every case that needs another try.

    The person at the device supplies the code. Never approve the only waiting
    device without it: anyone can open a sign-in page on a public server.
    """
    code = validate_code(code)
    if user is None:
        names = [entry["name"] for entry in admin.users()]
        if len(names) != 1:
            return {"node": None, "reason": "user", "users": names}
        user = names[0]
    if AUTH_ID.fullmatch(code):
        matches = [code]
    else:
        waiting = pending_auth_ids()
        matches = ([auth_id for auth_id in waiting if auth_id.endswith(code)]
                   or [auth_id for auth_id in waiting if auth_id.casefold().endswith(code.casefold())])
    if len(matches) != 1:
        return {"node": None, "reason": "ambiguous" if matches else "missing"}
    try:
        result = execute_admin_action("register", {"user": user, "auth_id": matches[0]}, expected_endpoint=admin.endpoint)
    except AdminError:
        return {"node": None, "reason": "refused"}
    return {"node": result["node"], "user": user}
