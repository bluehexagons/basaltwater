"""Isolated loopback server for a single prepared build. Run with python3 -I."""

from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import shutil
import stat
import sys
import time
from urllib.parse import unquote


_FRAME = b"""<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Play prepared build</title><link rel="icon" href="data:,">
<style>
body{margin:0;background:#151822;color:white;font:16px system-ui;display:grid;place-items:center;min-height:100dvh}
iframe{border:0;background:black;width:min(100vw,1100px);height:min(85dvh,740px)}
button{font:inherit;padding:.8rem 1.6rem;border:0;border-radius:.5rem;cursor:pointer}
@media(max-width:800px){iframe{width:100vw;height:100dvh}}
</style>
<button onclick="this.hidden=true;const game=document.querySelector('iframe');game.hidden=false;
game.src='game/index.html';game.focus()">Launch game</button>
<iframe hidden title="Prepared game" allow="fullscreen; autoplay; gamepad"
 sandbox="allow-scripts allow-pointer-lock allow-orientation-lock"></iframe></html>"""


class GameHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # Never log link credentials.

    def do_GET(self):
        path = unquote(self.path.partition("?")[0])
        if path == "/":
            self._reply(b"Playtest server\n", "text/plain")
            return
        server = self.server
        if (time.time() >= server.expires or not path.startswith(server.prefix)
                or self.headers.get("Service-Worker") or self.headers.get("Sec-Fetch-Dest") == "serviceworker"):
            self.send_error(404)
            return
        relative = path[len(server.prefix):]
        if not relative:
            self._reply(_FRAME, "text/html")
            return
        entry = server.files.get(relative)
        if not entry:
            self.send_error(404)
            return
        try:
            fd = os.open(server.payload / entry["sha256"], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != entry["size"]
                        or hashlib.file_digest(stream, "sha256").hexdigest() != entry["sha256"]):
                    self.send_error(404)
                    return
                stream.seek(0)
                mime, encoding = mimetypes.guess_type(relative)
                self._reply(stream, mime or "application/octet-stream", size=info.st_size, encoding=encoding)
        except OSError:
            self.send_error(404)

    def _reply(self, body, mime, *, size=None, encoding=None):
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body) if size is None else size))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        policy = "frame-ancestors 'self'; object-src 'none'; form-action 'none'"
        if size is not None:
            policy += "; sandbox allow-scripts allow-pointer-lock allow-orientation-lock"
        self.send_header("Content-Security-Policy", policy)
        if size is not None:
            # The sandbox gives the game an opaque origin, including module and WASM fetches.
            self.send_header("Access-Control-Allow-Origin", "*")
            if encoding in {"gzip", "br"}:
                self.send_header("Content-Encoding", encoding)
        self.end_headers()
        if size is None:
            self.wfile.write(body)
        else:
            shutil.copyfileobj(body, self.wfile)


class PlayServer(ThreadingHTTPServer):
    def __init__(self, directory, port):
        session = json.loads((directory / "session.json").read_bytes())
        self.prefix = "/" + session["key"] + "/"
        self.expires = session["expires"]
        self.payload = directory / "payload"
        self.files = {"game/" + item["path"]: item for item in session["entries"]}
        super().__init__(("127.0.0.1", port), GameHandler)

    def service_actions(self):
        if self.files and time.time() >= self.expires:
            shutil.rmtree(self.payload, ignore_errors=True)
            self.files.clear()


if __name__ == "__main__":
    with PlayServer(Path.cwd(), int(sys.argv[1])) as server:
        server.serve_forever()
