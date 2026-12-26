"""One-time codes, generated secrets and OpenSSH key operations for the broker."""

from __future__ import annotations

import base64
import binascii
from collections.abc import Callable
import hashlib
import hmac
import os
import re
import secrets
import string
import struct
import subprocess
import tempfile
import time
from urllib.parse import parse_qs, urlsplit

from lib.privilege_execution import ENVIRONMENT
from lib.secret_store import SecretError

SSH_KEYGEN = "/usr/bin/ssh-keygen"
_TOTP_HASHES = {"SHA1": hashlib.sha1, "SHA256": hashlib.sha256, "SHA512": hashlib.sha512}
_PUBLIC_KEY = re.compile(r"[a-z0-9@.-]{4,64} [A-Za-z0-9+/]{40,4000}={0,2}(?: .{0,200})?\Z")


def _totp_settings(seed: str) -> tuple[bytes, int, int, str]:
    """Read the key, digits, period and algorithm from a base32 seed or an otpauth:// URL."""
    digits, period, algorithm = 6, 30, "SHA1"
    try:
        if seed.strip().lower().startswith("otpauth://"):
            query = {key.lower(): values[0] for key, values in parse_qs(urlsplit(seed.strip()).query).items()}
            seed = query["secret"]
            digits, period = int(query.get("digits", digits)), int(query.get("period", period))
            algorithm = query.get("algorithm", algorithm).upper().replace("-", "")
        text = re.sub(r"[\s-]", "", seed).upper().rstrip("=")
        key = base64.b32decode(text + "=" * (-len(text) % 8))
        if not key or not 6 <= digits <= 8 or not 10 <= period <= 300 or algorithm not in _TOTP_HASHES:
            raise ValueError
    except (KeyError, ValueError, binascii.Error):
        raise SecretError("The stored one-time code seed is not valid") from None
    return key, digits, period, algorithm


def totp_period(seed: str) -> int:
    """How many seconds each code lasts."""
    return _totp_settings(seed)[2]


def totp_code(seed: str, now: float | None = None) -> str:
    """Compute the code for a moment, by default the current one."""
    key, digits, period, algorithm = _totp_settings(seed)
    value = hmac.new(key, struct.pack(">Q", int((time.time() if now is None else now) // period)), _TOTP_HASHES[algorithm]).digest()
    offset = value[-1] & 15
    return str((struct.unpack(">I", value[offset:offset + 4])[0] & 0x7FFFFFFF) % 10 ** digits).zfill(digits)


def generate_password(length: int = 32) -> str:
    """Letters and digits only, so the value needs no quoting anywhere."""
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def _ssh_keygen(arguments: list[str], run: Callable, *, data: str = "", failure: str) -> str:
    try:
        result = run([SSH_KEYGEN, *arguments], input=data, capture_output=True, text=True, timeout=10, check=False,
                     env=ENVIRONMENT, cwd="/")
    except (OSError, subprocess.SubprocessError):
        raise SecretError("ssh-keygen is unavailable") from None
    if result.returncode:
        raise SecretError(failure)
    return result.stdout


def public_key(private_key: str, *, run: Callable = subprocess.run) -> str:
    """Derive the public half; this also rejects encrypted and malformed keys."""
    return " ".join(_ssh_keygen(["-y", "-P", "", "-f", "/dev/stdin"], run, data=private_key.replace("\r\n", "\n").rstrip("\n") + "\n",
                                failure="This is not an SSH private key without a passphrase").split()[:2])


def generate_ssh_key(directory: str | None = None, *, run: Callable = subprocess.run) -> str:
    with tempfile.TemporaryDirectory(prefix="secret-key-", dir=directory) as private:
        path = os.path.join(private, "key")
        _ssh_keygen(["-q", "-t", "ed25519", "-N", "", "-C", "", "-f", path], run, failure="An SSH key could not be generated")
        with open(path, encoding="ascii") as stream:
            return stream.read()


def sign_certificate(authority: str, key: str, *, identity: str, principals: list[str], seconds: int,
                     directory: str | None = None, run: Callable = subprocess.run) -> str:
    """Certify a public key for named accounts until a deadline."""
    if not isinstance(key, str) or not _PUBLIC_KEY.fullmatch(key.strip()):
        raise SecretError("Supply one OpenSSH public key")
    with tempfile.TemporaryDirectory(prefix="secret-cert-", dir=directory) as private:
        for name, text in (("authority", authority.rstrip("\n") + "\n"), ("key.pub", key.strip() + "\n")):
            with open(os.open(os.path.join(private, name), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as stream:
                stream.write(text)
        _ssh_keygen(["-q", "-s", os.path.join(private, "authority"), "-I", identity, "-n", ",".join(principals),
                     "-V", f"-1m:+{seconds}s", "-z", str(secrets.randbits(63)), os.path.join(private, "key.pub")],
                    run, failure="The certificate could not be signed")
        with open(os.path.join(private, "key-cert.pub"), encoding="ascii") as stream:
            return stream.read().strip()
