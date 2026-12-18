"""Redact common credential encodings before displaying diagnostic text."""

from __future__ import annotations

import re
import urllib.parse


_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)",
    re.DOTALL,
)
_SENSITIVE_HEADER = re.compile(
    # A timestamp, a tool name or a request trace may precede the header.
    # Consume the whole value, including subsequent cookie or Digest fields.
    r"(?im)(?:^[ \t]*(?:[<>][ \t]+)?|(?<![\w-]))"
    r"((?:proxy-)?authorization|cookie|set-cookie)[ \t]*[:=][^\r\n]*"
)
_CREDENTIAL_NAME = (
    r"(?:[a-z0-9_-]*[_-])?"
    r"(?:authorization|cookie|password|passwd|(?:client[_-]?)?secret|api[_-]?key|"
    r"credentials?|private[_-]?key|secret[_-]?access[_-]?key|access[_-]?key[_-]?id|"
    r"(?:(?:access|auth|oauth|refresh|id|session)[_-]?)?token)"
)
_CREDENTIAL_FIELD = re.compile(
    rf'''(?ix)(?P<field>(?P<quote>["']?)\b{_CREDENTIAL_NAME}(?P=quote))'''
    r'''(?P<separator>[ \t]*[:=][ \t]*)(?:bearer[ \t]+|basic[ \t]+)?'''
    r'''(?P<value>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\[redacted\]|<redacted>|[^\s,;}\]]+)'''
)
_SECRET_OPTION = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])--?(?:[a-z0-9_-]+[-_])?"
    r"(?:password|passwd|secret|token|api[-_]?key|private[-_]?key|credentials?)(?:=|[ \t]+)"
)
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)(?<![?&A-Za-z0-9_-])(?P<key>[A-Za-z_][A-Za-z0-9_-]*)[ \t]*=[ \t]*"
)
_SECRET_KEY_MARKERS = (
    "password", "passwd", "secret", "token", "api_key", "api-key",
    "private_key", "private-key", "credential",
)
_BARE_CREDENTIAL = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{50,}"
    r"|sk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{24,}|xox[baprs]-[A-Za-z0-9-]{20,}"
    r"|glpat-[A-Za-z0-9_-]{20,}|eyJ[A-Za-z0-9_-]{7,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})"
)
_AUTH_SCHEME = re.compile(r"(?i)(\bBearer[ \t]+)[A-Za-z0-9._~+/-]+={0,2}")
_URL_USERINFO = re.compile(r"(\b[a-z][a-z0-9+.-]*://)[^\s/?#@<>]+@", re.IGNORECASE)
_URL = re.compile(r'''\b[a-z][a-z0-9+.-]*://[^\s<>()"']+''', re.IGNORECASE)
# Deploy sources select a branch or tag here, which is needed to read a setup log.
_DEPLOY_SELECTOR = re.compile(r"(?:(?:branch|tag)=[A-Za-z0-9][A-Za-z0-9._/+-]*(?:&public-udp=off)?|public-udp=off)")
_SECRET_QUERY_PARAMETERS = {
    "access_token", "api_key", "apikey", "authorization", "client_secret",
    "credential", "key", "password", "refresh_token", "secret", "sig", "signature",
    "id_token", "session_token", "token", "x_amz_credential", "x_amz_security_token", "x_amz_signature",
    "x_goog_credential", "x_goog_signature",
}


def diagnostic_field_repr(key: str, value: object) -> str:
    """Discard sensitive context values before rendering even nested objects."""
    if re.fullmatch(_CREDENTIAL_NAME, key, re.IGNORECASE):
        return "[redacted]"
    return repr(redact_diagnostic_text(value) if isinstance(value, str) else value)


def _shell_word_end(text: str, start: int, quote: str | None) -> int:
    """Find the end of a shell word without evaluating substitutions."""
    index = start
    while index < len(text):
        character = text[index]
        if quote:
            if character == quote:
                quote = None
            elif character == "\\" and quote == '"' and index + 1 < len(text):
                index += 1
        elif character in {"'", '"'}:
            quote = character
        elif character == "\\" and index + 1 < len(text):
            index += 1
        elif character.isspace() or character in ";&|":
            break
        index += 1
    return index


def _redact_shell_values(message: str, marker: str, *, assignments: bool = False) -> str:
    starts = {}
    if assignments:
        starts.update(
            (match.end(), match.start()) for match in _SECRET_ASSIGNMENT.finditer(message)
            if any(key in match["key"].lower() for key in _SECRET_KEY_MARKERS)
        )
    starts.update((match.end(), match.start()) for match in _SECRET_OPTION.finditer(message))
    parts = []
    previous_end = 0
    for start, prefix in sorted(starts.items()):
        if start < previous_end:
            continue
        quote = message[prefix - 1] if prefix and message[prefix - 1] in {"'", '"'} else None
        end = _shell_word_end(message, start, quote)
        if quote and end > start and message[end - 1] == quote:
            end -= 1
        if end > start:
            parts.extend((message[previous_end:start], marker))
            previous_end = end
    parts.append(message[previous_end:])
    return "".join(parts)


def _redact_url(match: re.Match[str]) -> str:
    try:
        url = urllib.parse.urlsplit(match[0])
        if url.scheme == "file" and not url.netloc:
            return match[0]
        if not url.hostname:
            return "[invalid URL redacted]"
        parameters = urllib.parse.parse_qsl(url.query, keep_blank_values=True)
        safe_parameters = [
            (key, "[redacted]" if key.lower().replace("-", "_") in _SECRET_QUERY_PARAMETERS else value)
            for key, value in parameters
        ]
        path = url.path
        if url.hostname == "hooks.slack.com" and path.startswith("/services/"):
            path = "/services/[redacted]"
        elif url.hostname in {"discord.com", "discordapp.com"} and path.startswith("/api/webhooks/"):
            path = "/api/webhooks/[redacted]"
        port = url.port
        fragment = url.fragment
        if fragment and not _DEPLOY_SELECTOR.fullmatch(fragment):
            fragment = "[redacted]"
        if url.username is None and fragment == url.fragment and parameters == safe_parameters and path == url.path:
            return match[0]
        host = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
        if port is not None:
            host += f":{port}"
        query = urllib.parse.urlencode(safe_parameters, safe="[]")
        return urllib.parse.urlunsplit((url.scheme, host, path, query, fragment))
    except ValueError:
        return "[invalid URL redacted]"


def _redact_field(match: re.Match[str]) -> str:
    value = match["value"]
    if value in {"[redacted]", "<redacted>"}:
        return match[0]
    quote = value[0] if value.startswith(('"', "'")) else ""
    return f"{match['field']}{match['separator']}{quote}[redacted]{quote}"


def redact_diagnostic_text(message: str, *, shell_command: bool = False) -> str:
    """Hide credential-shaped data while retaining diagnostic context."""
    message = _PRIVATE_KEY.sub("[private key redacted]", message)
    message = _SENSITIVE_HEADER.sub(lambda match: f"{match[1]}: [redacted]", message)
    message = _URL_USERINFO.sub(r"\1", message)
    message = _URL.sub(_redact_url, message)
    marker = "<redacted>" if shell_command else "[redacted]"
    message = _redact_shell_values(message, marker, assignments=shell_command)
    message = _CREDENTIAL_FIELD.sub(_redact_field, message)
    message = _AUTH_SCHEME.sub(r"\1[redacted]", message)
    return _BARE_CREDENTIAL.sub("[redacted]", message)
