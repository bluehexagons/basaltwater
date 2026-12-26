"""Approve a waiting device from the short code its sign-in page shows.

Headscale cannot list devices that wait for approval. Nginx sends the Auth ID of
each opened sign-in page to the journal instead. Headscale forgets an Auth ID
after 15 minutes, and approving one needs root on this server.
"""

from __future__ import annotations

import re

from lib.headscale.admin import AdminError, NativeAdmin, execute_admin_action
from lib.headscale.client import native
from lib.headscale.portal import CODE_LENGTH
from lib.headscale.server import PENDING_LOG_TAG

AUTH_ID = re.compile(r"hskey-authreq-[A-Za-z0-9_-]{24}")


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


def match_pending(code: str) -> tuple[str | None, str | None]:
    """Return the one Auth ID this code names, or why there is none.

    The person at the device supplies the code. Never offer the only waiting
    device without it: anyone can open a sign-in page on a public server.
    """
    code = validate_code(code)
    if AUTH_ID.fullmatch(code):
        return code, None
    waiting = pending_auth_ids()
    matches = ([auth_id for auth_id in waiting if auth_id.endswith(code)]
               or [auth_id for auth_id in waiting if auth_id.casefold().endswith(code.casefold())])
    return (matches[0], None) if len(matches) == 1 else (None, "ambiguous" if matches else "missing")


def approve_pending(admin: NativeAdmin, code: str, user: str | None) -> dict:
    """Approve one exact match; explain every case that needs another try."""
    code = validate_code(code)
    if user is None:
        names = [entry["name"] for entry in admin.users()]
        if len(names) != 1:
            return {"node": None, "reason": "user", "users": names}
        user = names[0]
    auth_id, reason = match_pending(code)
    if auth_id is None:
        return {"node": None, "reason": reason}
    try:
        result = execute_admin_action("register", {"user": user, "auth_id": auth_id}, expected_endpoint=admin.endpoint)
    except AdminError:
        return {"node": None, "reason": "refused"}
    return {"node": result["node"], "user": user}
