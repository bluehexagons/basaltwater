"""Data, share, Samba and routine form submissions after panel dispatch and CSRF checks."""

from __future__ import annotations

import html
import os
from http import HTTPStatus
from typing import TYPE_CHECKING

from common.service_tools.web_panel_shares_data import render_shares_data
from common.service_tools.web_panel_data_actions import (
    VERIFY_ACTION,
    findings_url,
    render_review as render_data_review,
    render_failed_review as render_data_inputs,
    render_saved_review as render_saved_data_review,
    unavailable_reason as data_unavailable,
)
from common.service_tools.web_panel_data_compare import render_comparison
from common.service_tools.web_panel_samba import (
    PASSWORD_ACTIONS,
    render_review as render_samba_review,
    render_saved_review as render_saved_samba_review,
    unavailable_reason as samba_unavailable,
)
from common.service_tools.web_panel_share_actions import (
    render_review as render_share_review,
    render_saved_review as render_saved_share_review,
    unavailable_reason as shares_unavailable,
)
from common.service_tools import web_panel_routine_actions as routine_actions
from lib.data_client import RecoveryRequestUnconfirmed
from lib.data_preview import valid_comparison_fields
from common.service_tools.web_panel_styles import PAGE_STYLE

if TYPE_CHECKING:
    from common.service_tools.web_panel_service import WebPanelHandler


def handle_data_comparison(handler: WebPanelHandler, values: dict[str, list[str]]) -> None:
    if "csrf" not in values or any(len(entries) != 1 for entries in values.values()):
        handler._send(HTTPStatus.BAD_REQUEST, "Invalid comparison request\n", "text/plain")
        return
    fields = {key: entries[0] for key, entries in values.items() if key != "csrf"}
    if not valid_comparison_fields(fields):
        handler._send(HTTPStatus.BAD_REQUEST, "Invalid comparison request\n", "text/plain")
        return
    try:
        result = handler.state.data.previews.prepare(fields)
    except (ValueError, OSError, RuntimeError) as exc:
        message = (str(exc) if isinstance(exc, RecoveryRequestUnconfirmed) else
                   "The versions could not be loaded. Reload the findings and check the task’s mounts. File recovery is still available.")
        body = render_shares_data(handler.state, PAGE_STYLE, {"view": "scrubs"}, error=message)
        handler._send(HTTPStatus.UNPROCESSABLE_ENTITY, body, "text/html")
        return
    body = render_shares_data(handler.state, PAGE_STYLE, {"view": "scrubs"},
                              review=render_comparison(fields, result, handler.state.csrf_token))
    handler._send(HTTPStatus.OK, body, "text/html", headers={"X-Accel-Buffering": "no"})


def handle_data_action(handler: WebPanelHandler, path: str, values: dict[str, list[str]]) -> None:
    reviewing = path.endswith("/review")
    verifying = path == VERIFY_ACTION
    batch = (reviewing or verifying) and "items" in values
    expected = ({"action", "directory", "database", "file", "backup", "finding"} if reviewing or verifying
                else {"ticket", "confirmation"})
    if batch:
        expected = {"action", "directory", "database", "items"}
    if (set(values) != expected | {"csrf"}
            or any(len(entries) != 1 for key, entries in values.items() if not (batch and key == "items"))):
        handler._send(HTTPStatus.BAD_REQUEST, "Invalid recovery action\n", "text/plain")
        return
    csrf = f'<input type="hidden" name="csrf" value="{html.escape(handler.state.csrf_token, quote=True)}">'
    try:
        fields = {key: entries if batch and key == "items" else entries[0]
                  for key, entries in values.items() if key != "csrf"}
        if reviewing:
            if reason := data_unavailable(handler.state.data.snapshot()):
                raise ValueError(reason)
            review = render_data_review(handler.state.data, fields, csrf)
            handler._send(HTTPStatus.OK, render_shares_data(handler.state, PAGE_STYLE, {"view": "scrubs"}, review=review), "text/html")
            return
        if verifying:
            if fields["action"] != "verify":
                raise ValueError("This action requires a separate recovery review")
            ticket, parameters = handler.state.data.prepare(fields)
            handler.state.data.submit(ticket, "")
        else:
            parameters = handler.state.data.reviewed(fields["ticket"])
            handler.state.data.submit(fields["ticket"], fields["confirmation"])
    except (OSError, ValueError, RuntimeError) as exc:
        review = ""
        message = "The recovery request could not be confirmed. Check Recovery activity before trying again. Reviews expire after five minutes. A lost response is never replayed."
        if reviewing:
            message = "Recovery review could not be prepared: " + str(exc) if isinstance(exc, ValueError) else "Recovery review is unavailable. Check the snapshot and local recovery service."
            try:
                review = render_data_inputs(fields, csrf)
            except ValueError:
                pass
        elif isinstance(exc, RecoveryRequestUnconfirmed) or verifying and isinstance(exc, ValueError):
            message = str(exc)
        elif not verifying:
            try:
                value = handler.state.data.reviewed(fields["ticket"])
                review = render_saved_data_review(fields["ticket"], value, csrf)
                if isinstance(exc, ValueError):
                    message = "The recovery request could not be confirmed: " + str(exc) + "."
            except ValueError:
                pass
        handler._send(HTTPStatus.UNPROCESSABLE_ENTITY if reviewing else HTTPStatus.CONFLICT,
                   render_shares_data(handler.state, PAGE_STYLE, {"view": "scrubs"}, review=review, error=message), "text/html")
        return
    handler._send(HTTPStatus.SEE_OTHER, "", "text/plain", headers={"Location": findings_url(parameters, "recovery-status")})


def handle_routine_action(handler: WebPanelHandler, path: str, values: dict[str, list[str]]) -> None:
    action = path.rsplit("/", 1)[-1]
    try:
        fields = routine_actions.parse_fields(values, action)
    except ValueError:
        handler._send(HTTPStatus.BAD_REQUEST, "Invalid routine action\n", "text/plain")
        return
    query = {"view": routine_actions.view_for(fields["kind"])} if action == "review" else {"view": fields["view"]}
    csrf = f'<input type="hidden" name="csrf" value="{html.escape(handler.state.csrf_token, quote=True)}">'
    try:
        if action == "review":
            if reason := routine_actions.unavailable_reason(handler.state.routines.snapshot()):
                raise ValueError(reason)
            review = routine_actions.render_review(handler.state.routines, fields, csrf)
            handler._send(HTTPStatus.OK, render_shares_data(handler.state, PAGE_STYLE, query, review=review), "text/html")
            return
        if action == "submit":
            handler.state.routines.submit(fields["ticket"], fields["confirmation"])
        else:
            handler.state.admin.cancel(fields["id"])
    except (OSError, ValueError, RuntimeError) as exc:
        review, submitted = "", None
        message = "The routine request could not be confirmed. Check routine activity and approval requests before trying again; a lost response does not establish whether the request was accepted."
        if action == "review":
            message = str(exc) if isinstance(exc, ValueError) else "Routine review is unavailable. Check the snapshot and privilege approval service."
            if fields["op"] == "save":
                query.update({"routine": fields["original"]} if fields["original"] else {"form": fields["kind"]})
                submitted = fields
        elif action == "submit":
            try:
                value = handler.state.routines.reviewed(fields["ticket"])
                review = routine_actions.render_saved_review(fields["ticket"], value, csrf)
                query = {"view": routine_actions.view_for((value["after"] or value["before"])["kind"])}
                message = str(exc) if isinstance(exc, ValueError) else message
            except ValueError:
                pass
        handler._send(HTTPStatus.UNPROCESSABLE_ENTITY if action == "review" else HTTPStatus.CONFLICT,
                   render_shares_data(handler.state, PAGE_STYLE, query, review=review, error=message, routine_fields=submitted), "text/html")
        return
    handler._send(HTTPStatus.SEE_OTHER, "", "text/plain", headers={"Location": "/shares-data?view=" + query["view"]})


def handle_share_action(handler: WebPanelHandler, path: str, values: dict[str, list[str]]) -> None:
    if path.endswith("/review"):
        kind = values.get("kind", [""])
        expected = ({"kind", "name", "revision", "original", "path", "access", "users"}
                    if kind == ["save"] else {"kind", "name", "revision"} if kind == ["remove"] else set())
        valid = (bool(expected) and set(values) in (expected | {"csrf"}, expected - {"users"} | {"csrf"})
                 and all(len(entries) == 1 for key, entries in values.items() if key != "users")
                 and len(values.get("users", [])) <= 64)
    else:
        expected = {"ticket", "confirmation"} if path.endswith("/submit") else {"id"}
        valid = set(values) == expected | {"csrf"} and all(len(entries) == 1 for entries in values.values())
    if not valid:
        handler._send(HTTPStatus.BAD_REQUEST, "Invalid share action\n", "text/plain")
        return
    csrf = f'<input type="hidden" name="csrf" value="{html.escape(handler.state.csrf_token, quote=True)}">'
    try:
        fields = {key: entries if key == "users" else entries[0] for key, entries in values.items() if key != "csrf"}
        if path.endswith("/review") and fields["kind"] == "save":
            fields.setdefault("users", [])
        if path.endswith("/review"):
            if reason := shares_unavailable(handler.state.share_actions.snapshot()):
                raise ValueError(reason)
            review = render_share_review(handler.state.share_actions, fields, csrf)
            handler._send(HTTPStatus.OK, render_shares_data(handler.state, PAGE_STYLE, {"view": "shares"}, review=review), "text/html")
            return
        if path.endswith("/submit"):
            handler.state.share_actions.submit(fields["ticket"], fields["confirmation"])
        else:
            handler.state.admin.cancel(fields["id"])
    except (OSError, ValueError, RuntimeError) as exc:
        query, submitted, review = {"view": "shares"}, None, ""
        message = (str(exc) if path.endswith("/review") and isinstance(exc, ValueError) else
                   "The share request could not be confirmed. Check share activity and approval requests before trying again. Reviews expire after five minutes and require the exact share name.")
        if path.endswith("/review") and fields["kind"] == "save":
            query.update({"edit": fields["original"]} if fields["original"] else {"form": "add"})
            submitted = fields
        elif path.endswith("/submit"):
            try:
                value = handler.state.share_actions.reviewed(fields["ticket"])
                review = render_saved_share_review(fields["ticket"], value, csrf)
                if isinstance(exc, ValueError):
                    message = "The share request could not be confirmed: " + str(exc) + "."
            except ValueError:
                pass
        handler._send(HTTPStatus.CONFLICT, render_shares_data(handler.state, PAGE_STYLE, query, review=review,
                                                        error=message, share_fields=submitted), "text/html")
        return
    handler._send(HTTPStatus.SEE_OTHER, "", "text/plain", headers={"Location": "/shares-data?view=shares"})


def handle_samba_action(handler: WebPanelHandler, path: str, values: dict[str, list[str]]) -> None:
    expected = ({"action", "username", "revision"} if path.endswith("/review")
                else {"ticket", "confirmation"} if path.endswith("/submit") else {"id"})
    password_fields = {"password", "password_repeat"}
    allowed = (expected | {"csrf"}, expected | {"csrf"} | password_fields) if path.endswith("/submit") else (expected | {"csrf"},)
    if set(values) not in allowed or any(len(entries) != 1 for entries in values.values()):
        handler._send(HTTPStatus.BAD_REQUEST, "Invalid Samba action\n", "text/plain")
        return
    if (password_fields & set(values) or values.get("action", [""])[0] in PASSWORD_ACTIONS) and (
        os.geteuid() == 0 or not handler.state.credential_transport_available()
        or handler.headers.get("X-Forwarded-Proto", "").lower() != "https"
    ):
        handler._send(HTTPStatus.FORBIDDEN, "Samba password entry requires the configured HTTPS panel\n", "text/plain")
        return
    try:
        fields = {key: entries[0] for key, entries in values.items() if key != "csrf"}
        if path.endswith("/review"):
            if reason := samba_unavailable(handler.state.samba.snapshot()):
                raise ValueError(reason)
            csrf = f'<input type="hidden" name="csrf" value="{html.escape(handler.state.csrf_token, quote=True)}">'
            review = render_samba_review(handler.state.samba, fields, csrf)
            handler._send(HTTPStatus.OK, render_shares_data(handler.state, PAGE_STYLE, {"view": "shares"}, review=review), "text/html")
            return
        if path.endswith("/submit"):
            handler.state.samba.submit(fields["ticket"], fields["confirmation"],
                                    **({key: fields[key] for key in password_fields} if password_fields <= fields.keys() else {}))
        else:
            handler.state.admin.cancel(fields["id"])
    except (OSError, ValueError, RuntimeError) as exc:
        review = ""
        message = "The Samba request could not be confirmed. Check Samba activity and approval requests before trying again. Reviews expire after five minutes. Password fields are cleared; unconfirmed submissions are never replayed."
        if path.endswith("/review") and isinstance(exc, ValueError):
            message = str(exc)
        elif path.endswith("/submit"):
            try:
                value = handler.state.samba.reviewed(fields["ticket"])
                csrf = f'<input type="hidden" name="csrf" value="{html.escape(handler.state.csrf_token, quote=True)}">'
                review = render_saved_samba_review(fields["ticket"], value, csrf)
                if isinstance(exc, ValueError):
                    message = "The Samba request could not be confirmed: " + str(exc) + ". Password fields are cleared."
            except ValueError:
                pass
        handler._send(HTTPStatus.CONFLICT, render_shares_data(handler.state, PAGE_STYLE, {"view": "shares"}, review=review, error=message), "text/html")
        return
    handler._send(HTTPStatus.SEE_OTHER, "", "text/plain", headers={"Location": "/shares-data?view=shares"})
