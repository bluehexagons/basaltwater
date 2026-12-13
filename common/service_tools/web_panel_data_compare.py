"""Opt-in comparison and temporary, authenticated media delivery."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import html
from http import HTTPStatus
import os
import re
import secrets
import threading
import time

from common.service_tools.web_panel_findings import task_key
from common.service_tools.web_panel_templates import render_heading
from common.service_tools.web_panel_refresh import render_log_time
from lib.data_client import compare_versions
from lib.data_preview import ALTERNATE_FIELD, COMPARE_ACTION, COMPARE_FIELDS, MEDIA_LIMIT, MEDIA_PATH, MEDIA_TYPES, identity

TTL = 300
LIMIT = 16
TOKEN = re.compile(r"[a-f0-9]{32}\Z")
RANGE = re.compile(r"bytes=([0-9]{0,12})-([0-9]{0,12})\Z")
STYLE = """
.scrub-compare-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%, 290px),1fr)); gap:14px; }
.scrub-version { min-width:0; overflow-wrap:anywhere; }
.scrub-version pre { white-space:pre-wrap; overflow:auto; max-height:24rem; }
.scrub-version img, .scrub-version audio, .scrub-version video { display:block; max-width:100%; margin-top:12px; }
.scrub-version img, .scrub-version video { max-height:24rem; object-fit:contain; }
.scrub-compare-picker { margin-bottom:14px; }
"""


@dataclass(frozen=True)
class Media:
    descriptor: int
    mime: str
    reviewed: list[int]
    expires: float


class PanelPreviews:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.media: dict[str, Media] = {}

    def _expire(self) -> None:
        now = time.monotonic()
        for token in [key for key, media in self.media.items() if media.expires <= now]:
            os.close(self.media.pop(token).descriptor)

    def prepare(self, fields: dict) -> dict:
        with compare_versions(fields) as (result, descriptors):
            for version, descriptor in zip((item for item in result["versions"] if "mime" in item), descriptors):
                reviewed = version["identity"]
                mime = version["mime"]
                try:
                    unchanged = identity(os.fstat(descriptor)) == reviewed
                except OSError:
                    unchanged = False
                if mime not in MEDIA_TYPES.values() or not 0 < reviewed[2] <= MEDIA_LIMIT or not unchanged:
                    version["note"] = "This version changed or cannot be embedded. Compare again."
                    continue
                token = secrets.token_hex(16)
                with self.lock:
                    self._expire()
                    if len(self.media) >= LIMIT:
                        os.close(self.media.pop(next(iter(self.media))).descriptor)
                    self.media[token] = Media(os.dup(descriptor), mime, reviewed, time.monotonic() + TTL)
                version["url"] = f"{MEDIA_PATH}?token={token}"
            return result

    @contextmanager
    def open(self, token: str):
        descriptor = None
        try:
            try:
                with self.lock:
                    self._expire()
                    media = self.media.get(token)
                    if media is None:
                        raise FileNotFoundError(token)
                    descriptor = os.dup(media.descriptor)
                if identity(os.fstat(descriptor)) != media.reviewed:
                    with self.lock:
                        if self.media.get(token) is media:
                            os.close(self.media.pop(token).descriptor)
                    raise FileNotFoundError(token)
            except OSError as exc:
                raise FileNotFoundError("Comparison expired or the file changed") from exc
            yield descriptor, media
        finally:
            if descriptor is not None:
                os.close(descriptor)


def _range(header: str, size: int) -> tuple[int, int]:
    match = RANGE.fullmatch(header)
    if match is None or not any(match.groups()):
        raise ValueError("Invalid byte range")
    first, last = match.groups()
    if not first:
        if int(last) == 0:
            raise ValueError("Empty suffix")
        return max(size - int(last), 0), size - 1
    start, end = int(first), min(int(last), size - 1) if last else size - 1
    if end < start:
        raise ValueError("Unsatisfiable range")
    return start, end


def serve_media(handler, previews: PanelPreviews, query: str) -> None:
    token = query.removeprefix("token=")
    if query == token or not TOKEN.fullmatch(token):
        handler._send(HTTPStatus.NOT_FOUND, "Preview unavailable\n", "text/plain")
        return
    try:
        with previews.open(token) as (descriptor, media):
            _stream(handler, descriptor, media)
    except FileNotFoundError:
        handler._send(HTTPStatus.GONE, "Comparison expired or file changed. Open Compare versions again.\n", "text/plain")


def _stream(handler, descriptor: int, media: Media) -> None:
    size = media.reviewed[2]
    requested = handler.headers.get_all("Range", [])
    try:
        if len(requested) > 1:
            raise ValueError("Multiple ranges")
        start, end = _range(requested[0], size) if requested else (0, size - 1)
    except ValueError:
        handler._send(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE, "Range unavailable\n", "text/plain",
                      headers={"Content-Range": f"bytes */{size}"})
        return
    try:
        handler.send_response(HTTPStatus.PARTIAL_CONTENT if requested else HTTPStatus.OK)
        handler.send_header("Content-Type", media.mime)
        handler.send_header("Content-Length", str(end - start + 1))
        handler.send_header("Accept-Ranges", "bytes")
        if requested:
            handler.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        handler.send_header("Cache-Control", "private, no-store")
        handler.send_header("X-Accel-Buffering", "no")
        handler.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
        handler.send_header("X-Content-Type-Options", "nosniff")
        handler.send_header("Cross-Origin-Resource-Policy", "same-origin")
        handler.end_headers()
        if handler.command == "HEAD":
            return
        deadline = time.monotonic() + 30
        while start <= end and time.monotonic() < deadline:
            chunk = os.pread(descriptor, min(64 * 1024, end - start + 1), start)
            if not chunk or identity(os.fstat(descriptor)) != media.reviewed:
                break
            handler.wfile.write(chunk)
            start += len(chunk)
        if start <= end:
            handler.close_connection = True
    except OSError:
        handler.close_connection = True


def _modified(value: int) -> str:
    try:
        stamp = datetime.fromtimestamp(value // 1_000_000_000, timezone.utc)
        return render_log_time(stamp.isoformat(), compact=True)
    except (OSError, OverflowError, ValueError):
        return "Unavailable"


def _card(version: dict, action: str = "") -> str:
    label = html.escape(version["label"])
    body = f'<article class="event scrub-version"><h3>{label}</h3>'
    if path := version.get("path"):
        body += f'<p><code>{html.escape(path)}</code></p>'
    if "size" in version:
        body += f'<p>{version["size"]:,} bytes · Modified {_modified(version["mtime_ns"])}</p>'
    if "checked_size" in version:
        body += f'<p class="event-meta">At last scrub check · {version["checked_size"]:,} bytes · Modified {_modified(version["checked_mtime_ns"])}</p>'
    if "sync_interval" in version:
        interval = html.escape(version["sync_interval"])
        body += f'<p class="event-meta">Sync schedule · {interval}'
        if "last_sync_ns" in version:
            body += f'<br>Last completed sync run · {_modified(version["last_sync_ns"])}'
        body += '</p>'
    if note := version.get("note"):
        body += f'<p>{html.escape(note)}</p>'
    if "text" in version:
        body += '<pre>' + html.escape(version["text"]) + '</pre>'
    if url := version.get("url"):
        source = html.escape(url, quote=True)
        if version["mime"].startswith("image/"):
            body += f'<img src="{source}" alt="Preview of {label.lower()}" loading="lazy">'
        else:
            tag = "video" if version["mime"].startswith("video/") else "audio"
            body += f'<{tag} controls preload="none" aria-label="Preview of {label.lower()}" src="{source}"></{tag}>'
    return body + action + '</article>'


def render_comparison(fields: dict, result: dict, csrf: str) -> str:
    scope = task_key(fields["directory"], fields["database"])
    body = '<section id="scrub-comparison">' + render_heading("Compare file versions", "diagnostics")
    body += f'<p><a href="/shares-data?view=scrubs&amp;scope={scope}#findings-heading">Back to this task’s findings</a></p>'
    token = f'<input type="hidden" name="csrf" value="{html.escape(csrf, quote=True)}">'
    inputs = ''.join(f'<input type="hidden" name="{key}" value="{html.escape(fields[key], quote=True)}">'
                     for key in sorted(COMPARE_FIELDS))
    choices = result.get("alternates", [])
    if len(choices) > 1 or (choices and not result.get("selected_alternate")):
        selected = result.get("selected_alternate")
        options = ''.join(f'<option value="{choice["key"]}"{" selected" if choice["key"] == selected else ""}>'
                          f'{html.escape(choice["label"] + " · " + choice["path"])}</option>' for choice in choices)
        body += (f'<form method="post" action="{COMPARE_ACTION}#scrub-comparison" class="diagnostic-filters data-filters scrub-compare-picker">'
                 f'{token}{inputs}<div><label for="alternate-copy">Alternate copy</label>'
                 f'<select id="alternate-copy" name="{ALTERNATE_FIELD}">{options}</select></div><button>Compare selected copy</button></form>')
    if observation := result["observation"]:
        body += '<p><strong>' + html.escape(observation) + '</strong></p>'
    body += '<p class="data-notice">File samples and format checks are clues. Verify against parity before relying on either copy.</p>'
    if notice := result.get("restore_notice"):
        body += f'<p class="data-notice">{html.escape(notice)}</p>'
    current, alternate = result["versions"]
    restore = ""
    if alternate.get("can_restore"):
        backup = html.escape(alternate["path"], quote=True)
        restore = (f'<form method="post" action="/actions/data/review" class="data-recovery-form">{token}{inputs}'
                   f'<input type="hidden" name="backup" value="{backup}">'
                   '<button name="action" value="restore">Review restoring this copy</button></form>')
    return body + '<div class="scrub-compare-grid">' + _card(current) + _card(alternate, restore) + '</div></section>'
