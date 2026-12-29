"""Name the agent thread behind a local process.

Every thread runs as the same account, so this separates cooperating threads.
It is not a boundary against a hostile one, which could copy another thread's
identity.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import os
import re

AGENT_PROGRAMS = frozenset({
    "agy", "antigravity", "claude", "codex", "copilot", "cursor-agent", "gemini", "goose", "kilo", "opencode", "vibe",
})
_RUNTIMES = frozenset({"bun", "deno", "node", "nodejs", "python", "python3"})
# Ancestors that start many unrelated sessions, so none of them identifies one.
_SHARED = frozenset({
    "(sd-pam)", "cron", "init", "login", "screen", "sshd", "sshd-session", "systemd", "t3", "tmux: server", "xrdp-sesman",
})
_THREAD_ID = re.compile(rb"[A-Za-z0-9_-]{8,64}\Z")
MAX_ANCESTORS = 64


def valid_thread_id(value: object) -> bool:
    """Match exactly the thread identifiers recognized in a process environment."""
    return isinstance(value, str) and value.isascii() and bool(_THREAD_ID.fullmatch(value.encode("ascii")))


@dataclass(frozen=True)
class Holder:
    """key identifies the thread and process its current root; label is for people."""
    key: str
    label: str
    process: str


@dataclass(frozen=True)
class _Process:
    pid: int
    parent: int
    start: int
    name: str


def _stat(pid: int, proc: str) -> _Process:
    with open(f"{proc}/{pid}/stat", "rb") as stream:
        text = stream.read(4096).decode("utf-8", "replace")
    # The name can contain spaces and parentheses; the fields follow its last one.
    fields = text[text.rindex(")") + 2:].split()
    return _Process(pid, int(fields[1]), int(fields[19]), text[text.index("(") + 1:text.rindex(")")])


def _read(pid: int, name: str, proc: str) -> bytes:
    try:
        with open(f"{proc}/{pid}/{name}", "rb") as stream:
            return stream.read(256 * 1024)
    except OSError:
        return b""


def _agent_name(process: _Process, proc: str) -> str | None:
    arguments = [os.path.basename(part.decode("utf-8", "replace")) for part in _read(process.pid, "cmdline", proc).split(b"\0")[:2]]
    names = [process.name, *arguments[:1]]
    if arguments and arguments[0] in _RUNTIMES:
        names += [os.path.splitext(argument)[0] for argument in arguments[1:]]
    return next((name for name in names if name in AGENT_PROGRAMS), None)


def _thread_id(pid: int, proc: str) -> str | None:
    for item in _read(pid, "environ", proc).split(b"\0"):
        name, _, value = item.partition(b"=")
        if name == b"T3CODE_THREAD_ID" and _THREAD_ID.fullmatch(value):
            return value.decode()
    return None


def _boot(proc: str) -> str:
    with open(f"{proc}/sys/kernel/random/boot_id", encoding="ascii") as stream:
        return stream.read().strip()[:8]


def _process_key(process: _Process, proc: str) -> str:
    return f"process:{_boot(proc)}:{process.pid}:{process.start}"


def identify(pid: int, *, proc: str = "/proc") -> Holder:
    """Walk up from a process to the agent thread or shell session it belongs to.

    A T3 Code thread keeps its identity when its agent process restarts. Other
    sessions are identified by their outermost agent process, or without one by
    their outermost process.
    """
    chain = []
    while pid > 1 and len(chain) < MAX_ANCESTORS:
        process = _stat(pid, proc)
        if chain and process.name in _SHARED:
            break
        chain.append(process)
        pid = process.parent
    if not chain:
        raise OSError("The calling process could not be identified")
    chain.reverse()
    outer, agent = chain[0], None
    for process in chain:
        if agent := _agent_name(process, proc):
            outer = process
            break
    for process in chain[chain.index(outer):]:
        if thread := _thread_id(process.pid, proc):
            return Holder("t3:" + thread, f"{agent or outer.name} (T3 thread {thread[:8]})", _process_key(outer, proc))
    key = _process_key(outer, proc)
    return Holder(key, f"{agent or outer.name} (process {outer.pid})", key)


def descends_from(pid: int, process: str, *, proc: str = "/proc") -> bool:
    """Check ancestry from world-readable fields alone, for helpers without privileges."""
    for _ in range(MAX_ANCESTORS):
        if pid <= 1:
            return False
        current = _stat(pid, proc)
        if _process_key(current, proc) == process:
            return True
        pid = current.parent
    return False


def is_running(key: str, *, proc: str = "/proc") -> bool:
    """Check a process identity. A T3 thread can resume, so it never ends here."""
    if key.startswith("t3:"):
        return True
    try:
        return _process_key(_stat(int(key.split(":")[2]), proc), proc) == key
    except (OSError, ValueError, IndexError):
        return False


def running_keys(uid: int, *, proc: str = "/proc", stat: Callable[[str], os.stat_result] = os.stat) -> set[str]:
    """Collect the identity of every process and thread an account is running."""
    keys = set()
    for name in os.listdir(proc):
        if not name.isdigit():
            continue
        try:
            if stat(f"{proc}/{name}").st_uid != uid:
                continue
            keys.add(_process_key(_stat(int(name), proc), proc))
            if thread := _thread_id(int(name), proc):
                keys.add("t3:" + thread)
        except (OSError, ValueError):
            continue
    return keys
