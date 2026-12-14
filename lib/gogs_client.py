"""Authenticated, same-origin operations for a private Gogs repository."""

from __future__ import annotations

import getpass
import json
import ssl
import subprocess
import sys
import warnings
from contextlib import suppress
from html.parser import HTMLParser
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import (
    HTTPCookieProcessor, HTTPRedirectHandler, HTTPSHandler, Request, build_opener,
)

from lib.gogs_repository import gogs_origin, normalize_repository_url
from lib.types import JSONDict
from lib.validation import validate_git_ref_name, validate_no_control_characters
from lib.validators import validate_username


def _read_secret(label: str, *, stdin: bool) -> str:
    if stdin:
        if sys.stdin.isatty():
            raise ValueError("Pipe the secret from a private source or use the hidden prompt")
        value = sys.stdin.readline(4097).rstrip("\r\n")
    else:
        if not sys.stdin.isatty():
            raise RuntimeError(f"Provide the Gogs {label} using a terminal or --{label}-stdin")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                value = getpass.getpass(f"Gogs {label}: ")
            except (getpass.GetPassWarning, EOFError) as exc:
                raise RuntimeError("A hidden Gogs prompt is unavailable") from exc
    if not value or len(value) > 4096:
        raise ValueError(f"Missing or oversized Gogs {label}")
    validate_no_control_characters(value, f"Gogs {label}")
    return value


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class _Form(HTMLParser):
    """Recognize the intended POST form without trusting a server-supplied URL."""

    def __init__(self, action: str):
        super().__init__()
        self.action = action
        self.active = False
        self.csrf = ""

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        if tag == "form":
            self.active = (
                fields.get("action") == self.action
                and (fields.get("method") or "").lower() == "post"
            )
        elif self.active and tag == "input" and fields.get("name") == "_csrf":
            self.csrf = fields.get("value") or ""

    def handle_endtag(self, tag):
        if tag == "form":
            self.active = False


class GogsClient:
    def __init__(self, url: str, username: str | None, ca_cert: str | None):
        url = normalize_repository_url(url, label="Gogs repository URL")
        self.origin = gogs_origin(url)
        self.path = urlsplit(url).path.removesuffix(".git")
        self.owner, self.name = self.path[1:].split("/")
        self.username = username or self.owner
        if not validate_username(self.username.lower()):
            raise ValueError("Provide a valid Gogs account with --username")
        self._token = ""
        self._opener = build_opener(
            HTTPSHandler(context=ssl.create_default_context(cafile=ca_cert)),
            _NoRedirect(), HTTPCookieProcessor(),
        )

    def _keyring(self, action: str) -> str:
        request = (
            f"protocol=https\nhost={urlsplit(self.origin).netloc}\n"
            f"username={self.username}\n"
        )
        if action == "store":
            request += f"password={self._token}\n"
        result = subprocess.run(
            ["git", "credential-libsecret", action], input=request + "\n",
            capture_output=True, text=True, timeout=60, check=False,
        )
        if result.returncode:
            raise RuntimeError("Check git-credential-libsecret and unlock the desktop keyring")
        fields = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        if fields.get("username", self.username) != self.username:
            raise RuntimeError("The desktop keyring returned a different Gogs account")
        return fields.get("password", "")

    def _request(
        self, path: str, *, data: bytes | None = None, api: bool = False,
    ) -> tuple[int, bytes]:
        headers = {}
        if api:
            headers = {"Authorization": f"token {self._token}", "Content-Type": "application/json"}
        request = Request(self.origin + path, data=data, headers=headers)
        try:
            with self._opener.open(request, timeout=30) as response:
                body = response.read(1024 * 1024 + 1)
                if len(body) > 1024 * 1024:
                    raise RuntimeError("Unexpectedly large Gogs response")
                return response.status, body
        except HTTPError as exc:
            exc.close()
            return exc.code, b""
        except URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise TimeoutError from exc
            raise RuntimeError("Check Gogs connectivity and the trusted HTTPS certificate") from exc
        except HTTPException as exc:
            raise RuntimeError("Incomplete Gogs HTTPS response") from exc

    def _api(self, path: str, payload: JSONDict | None = None) -> JSONDict | None:
        data = json.dumps(payload).encode() if payload is not None else None
        status, body = self._request("/api/v1" + path, data=data, api=True)
        if status == 404 and path.startswith("/repos/") and data is None:
            return None
        if status != (201 if data is not None else 200):
            raise RuntimeError(f"Gogs API returned HTTP {status}. Check the token and permissions")
        try:
            result = json.loads(body)
        except ValueError as exc:
            raise RuntimeError("Gogs returned invalid API data") from exc
        if not isinstance(result, dict):
            raise RuntimeError("Unexpected Gogs API response")
        return result

    def authenticate(self, *, keyring: bool, token_stdin: bool) -> bool:
        """Verify account identity before saving anything. Return whether to store."""
        saved = self._keyring("get") if keyring else ""
        token = _read_secret("token", stdin=token_stdin) if token_stdin or not saved else saved
        if saved and saved != token:
            raise ValueError("A different token is already stored for this Gogs account")
        if not token.isascii() or not token.isalnum() or len(token) > 4096:
            raise ValueError("Expected a Gogs API access token")
        self._token = token
        account = self._api("/user") or {}
        login = account.get("username") or account.get("login")
        if not isinstance(login, str) or login.lower() != self.username.lower():
            raise RuntimeError("Gogs token belongs to a different account")
        return keyring and not saved

    def store_token(self) -> None:
        self._keyring("store")
        if self._keyring("get") != self._token:
            raise RuntimeError("Could not verify the stored Gogs credential")

    def ensure_private(self, *, create: bool) -> bool:
        """Only provision the authenticated user's own empty private repository."""
        path = "/repos" + self.path
        repo = self._api(path)
        created = repo is None
        if created:
            if not create or self.owner.lower() != self.username.lower():
                raise RuntimeError("Missing Gogs repository. Creation requires the owner and --create-private")
            self._api("/user/repos", {"name": self.name, "private": True, "auto_init": False})
            repo = self._api(path)
        if (
            not repo or str(repo.get("full_name")).lower() != self.path[1:].lower()
            or repo.get("private") is not True or repo.get("mirror") is not False
            or not isinstance(repo.get("permissions"), dict)
            or repo["permissions"].get("push") is not True
        ):
            raise RuntimeError("Expected a writable private Gogs repository at the requested path")
        return created

    def default_branch(self) -> str:
        repo = self._api("/repos" + self.path)
        if not repo or not isinstance(repo.get("default_branch"), str):
            raise RuntimeError("Gogs did not report its default branch")
        return repo["default_branch"]

    def _form_token(self, path: str, action: str) -> str:
        status, page = self._request(path)
        form = _Form(action)
        form.feed(page.decode("utf-8", errors="replace"))
        if status != 200 or not form.csrf:
            raise RuntimeError("Gogs form unavailable. Set the default branch in Gogs settings and retry")
        return form.csrf

    def set_default_branch(self, branch: str, *, password_stdin: bool) -> None:
        """Gogs exposes this setting through its browser session, outside API v1."""
        validate_git_ref_name(branch)
        login = "/user/login"
        csrf = self._form_token(login, login)
        data = urlencode({
            "_csrf": csrf, "user_name": self.username,
            "password": _read_secret("password", stdin=password_stdin),
        }).encode()
        status, _ = self._request(login, data=data)
        if status != 302:
            raise RuntimeError("Gogs login failed. Set the default branch in Gogs settings and retry")
        try:
            settings = self.path + "/settings/branches"
            action = settings + "/default_branch"
            csrf = self._form_token(settings, action)
            data = urlencode({"_csrf": csrf, "branch": branch}).encode()
            status, _ = self._request(action, data=data)
            if status != 302:
                raise RuntimeError("Gogs did not accept the default branch change")
        finally:
            with suppress(OSError, RuntimeError):
                self._request("/user/logout", data=urlencode({"_csrf": csrf}).encode())
