"""Bounded bidirectional process streaming with shared group cleanup."""

from __future__ import annotations

import codecs
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
import os
import selectors
import subprocess
import sys
import time
from typing import Callable, TextIO

from lib.remote_utils import (
    DEFAULT_COMMAND_TIMEOUT_SECONDS,
    CommandTimeoutError, _command_text, _terminate_timed_out_process, _validate_timeout,
)


_CALLER_OWNS_GROUP = ContextVar("streamed_process_caller_owns_group", default=False)


@contextmanager
def caller_process_group():
    """Keep nested commands in a disposable worker's supervised process group.

    Only a caller whose parent kills the entire group on every exit may use
    this. Ordinary commands retain independent timeout/cancellation groups.
    """
    token = _CALLER_OWNS_GROUP.set(True)
    try:
        yield
    finally:
        _CALLER_OWNS_GROUP.reset(token)


def run_streamed(
    command: list[str], *, timeout: float | None, on_output: Callable[[str], None],
    input_data: bytes | None = None, cwd: str | None = None,
    env: dict[str, str] | None = None,
    interactive: bool = False,
    on_error: Callable[[str], None] | None = None,
    discard_stderr: bool = False,
    on_input_request: Callable[[str], bytes | None] | None = None,
    pass_fds: tuple[int, ...] = (),
    cleanup_group_on_exit: bool = False,
) -> int:
    """Relay UTF-8 output while feeding stdin, without unbounded pipe waits.

    Long lines are emitted in chunks to bound memory. Callbacks must return
    promptly. The deadline includes input delivery and inherited output pipes.
    Interactive children retain the controlling terminal (for SSH passphrase
    prompts via /dev/tty), while stdin remains reserved for the payload. Only
    interactive callers may omit the deadline to allow time for a prompt.
    Controller-handled prompt responses use the pipes and work with either
    terminal policy, including SSH batch mode.
    Disposable wrappers may request group cleanup even after normal exit;
    this requires an isolated group and also removes pipe-detached helpers.
    """
    bound = _validate_timeout(timeout)
    if on_error is not None and discard_stderr:
        raise ValueError("Cannot capture and discard stderr together")
    if bound is None and not interactive:
        raise ValueError("Streaming requires a finite deadline")
    deadline = time.monotonic() + bound if bound is not None else None
    isolated = not interactive and not _CALLER_OWNS_GROUP.get()
    if cleanup_group_on_exit and not isolated:
        raise ValueError("Unconditional group cleanup requires an isolated command")
    process = subprocess.Popen(
        command, stdin=subprocess.PIPE if input_data is not None or on_input_request is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL if discard_stderr else subprocess.PIPE if on_error is not None else subprocess.STDOUT,
        bufsize=0, cwd=cwd, env=env, start_new_session=isolated, pass_fds=pass_fds,
    )
    offset = 0
    pending_input = input_data or b""
    try:
        with selectors.DefaultSelector() as selector:
            assert process.stdout is not None
            os.set_blocking(process.stdout.fileno(), False)
            selector.register(process.stdout, selectors.EVENT_READ)
            readers = {process.stdout: (codecs.getincrementaldecoder("utf-8")(errors="replace"), "", on_output)}
            if on_error is not None:
                assert process.stderr is not None
                os.set_blocking(process.stderr.fileno(), False)
                selector.register(process.stderr, selectors.EVENT_READ)
                readers[process.stderr] = (codecs.getincrementaldecoder("utf-8")(errors="replace"), "", on_error)
            if process.stdin is not None:
                os.set_blocking(process.stdin.fileno(), False)
                if pending_input or on_input_request is None:
                    selector.register(process.stdin, selectors.EVENT_WRITE)

            def emit_output(text: str, callback: Callable[[str], None]) -> None:
                nonlocal pending_input, offset
                response = on_input_request(text) if on_input_request is not None else None
                if response is None:
                    callback(text)
                    return
                if not isinstance(response, bytes) or len(response) > 32768:
                    raise ValueError("Invalid streamed prompt response")
                if offset != len(pending_input) or process.stdin is None or process.stdin.closed:
                    raise RuntimeError("Setup requested input before the upload completed")
                pending_input, offset = response, 0
                selector.register(process.stdin, selectors.EVENT_WRITE)

            while selector.get_map():
                remaining = deadline - time.monotonic() if deadline is not None else None
                if remaining is not None and remaining <= 0:
                    raise CommandTimeoutError(_command_text(command), bound)
                for key, event in selector.select(remaining):
                    if event & selectors.EVENT_WRITE:
                        try:
                            offset += os.write(key.fd, pending_input[offset:offset + 65536])
                        except BrokenPipeError:
                            offset = len(pending_input)
                            selector.unregister(key.fileobj)
                            key.fileobj.close()
                            continue
                        if offset == len(pending_input):
                            selector.unregister(key.fileobj)
                            if on_input_request is None:
                                key.fileobj.close()
                    else:
                        chunk = os.read(key.fd, 65536)
                        decoder, pending, callback = readers[key.fileobj]
                        pending += decoder.decode(chunk, final=not chunk)
                        while "\n" in pending:
                            line, pending = pending.split("\n", 1)
                            emit_output(line + "\n", callback)
                        if not chunk or len(pending) >= 65536:
                            if pending:
                                emit_output(pending, callback)
                                pending = ""
                        readers[key.fileobj] = (decoder, pending, callback)
                        if not chunk:
                            selector.unregister(key.fileobj)
                            key.fileobj.close()
            remaining = deadline - time.monotonic() if deadline is not None else None
            if remaining is not None and remaining <= 0:
                raise CommandTimeoutError(_command_text(command), bound)
            try:
                returncode = process.wait(timeout=remaining)
            except subprocess.TimeoutExpired as exc:
                raise CommandTimeoutError(_command_text(command), bound) from exc
            if cleanup_group_on_exit:
                _terminate_timed_out_process(process, isolated=True)
            return returncode
    except BaseException:
        # Interactive SSH shares the caller's process group. Never signal that
        # group on cancellation or callback failure: it includes the caller.
        _terminate_timed_out_process(process, isolated=isolated)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        raise
    finally:
        for stream in (process.stdin, process.stdout, process.stderr if on_error is not None else None):
            if stream is not None:
                stream.close()


class CommandOutputLimitError(subprocess.SubprocessError):
    """A bounded capture exceeded its shared stdout/stderr byte budget."""


def run_captured(
    command: list[str], *, timeout: float, max_bytes: int = 256 * 1024,
    input_data: bytes | None = None, cwd: str | None = None,
    env: dict[str, str] | None = None, capture_stderr: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Capture through the shared streaming supervisor, never unlimited pipes."""
    if type(max_bytes) is not int or max_bytes <= 0:
        raise ValueError("Capture byte limit must be a positive integer")
    output: list[str] = []
    errors: list[str] = []
    used = 0
    def append(target: list[str], text: str) -> None:
        nonlocal used
        used += len(text.encode("utf-8"))
        if used > max_bytes:
            raise CommandOutputLimitError(f"Command output exceeded {max_bytes} bytes")
        target.append(text)
    try:
        returncode = run_streamed(
            command, timeout=timeout, on_output=lambda text: append(output, text),
            on_error=(lambda text: append(errors, text)) if capture_stderr else None,
            discard_stderr=not capture_stderr, input_data=input_data, cwd=cwd, env=env,
        )
    except CommandTimeoutError as exc:
        # Preserve the captured-subprocess timeout interface used by callers.
        raise subprocess.TimeoutExpired(command, timeout) from exc
    return subprocess.CompletedProcess(command, returncode, "".join(output), "".join(errors))


class _BoundedTextBuffer:
    """Retain the beginning and rolling tail of a stream within a byte budget."""

    def __init__(self, max_bytes: int) -> None:
        self._max_bytes = max_bytes
        self._head_budget = max_bytes // 4
        self._tail_budget = max(1, max_bytes - self._head_budget)
        self._head: list[str] = []
        self._head_bytes = 0
        self._tail: deque[tuple[str, int]] = deque()
        self._tail_bytes = 0
        self._truncated = False

    def append(self, text: str) -> None:
        if not text:
            return
        size = len(text.encode("utf-8"))
        if not self._truncated and self._head_bytes + size <= self._head_budget:
            self._head.append(text)
            self._head_bytes += size
            return
        if size > self._tail_budget:
            encoded = text.encode("utf-8")[-self._tail_budget:]
            text = encoded.decode("utf-8", errors="ignore")
            size = len(text.encode("utf-8"))
            self._truncated = True
        self._tail.append((text, size))
        self._tail_bytes += size
        while self._tail_bytes > self._tail_budget and len(self._tail) > 1:
            _, dropped = self._tail.popleft()
            self._tail_bytes -= dropped
            self._truncated = True

    def text(self) -> str:
        head = "".join(self._head)
        tail = "".join(chunk for chunk, _ in self._tail)
        if not self._truncated:
            return head + tail
        if head and tail:
            return head + "\n... output omitted ...\n" + tail
        return tail or head


def _underlying_terminal_stream(stream: TextIO | None) -> TextIO | None:
    """Bypass SetupReport stream observers so raw subprocess output stays live without polluting notes."""
    while stream is not None and hasattr(stream, "underlying_stream"):
        stream = stream.underlying_stream
    return stream


def run_live_captured(
    command: list[str],
    *,
    timeout: float | None = DEFAULT_COMMAND_TIMEOUT_SECONDS,
    max_bytes: int = 128 * 1024,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    interactive: bool = False,
    stream_to_terminal: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Stream stdout/stderr live while keeping bounded head/tail text for classification.

    When ``interactive=True``, the child stays in the caller's session so tools
    such as ``sudo`` can prompt on ``/dev/tty`` and reuse tty credentials.
    """
    if type(max_bytes) is not int or max_bytes <= 0:
        raise ValueError("Capture byte limit must be a positive integer")
    stdout_buf = _BoundedTextBuffer(max_bytes)
    stderr_buf = _BoundedTextBuffer(max_bytes)
    stdout_sink = _underlying_terminal_stream(sys.stdout) if stream_to_terminal else None
    stderr_sink = _underlying_terminal_stream(sys.stderr) if stream_to_terminal else None

    def handle(buf: _BoundedTextBuffer, sink: TextIO | None, chunk: str) -> None:
        buf.append(chunk)
        if sink is not None:
            sink.write(chunk)
            sink.flush()

    try:
        returncode = run_streamed(
            command,
            timeout=timeout,
            interactive=interactive,
            on_output=lambda chunk: handle(stdout_buf, stdout_sink, chunk),
            on_error=lambda chunk: handle(stderr_buf, stderr_sink, chunk),
            cwd=cwd,
            env=env,
        )
    except CommandTimeoutError as exc:
        raise CommandTimeoutError(
            exc.command,
            exc.timeout,
            stderr_buf.text() or stdout_buf.text() or exc.stderr,
        ) from None
    return subprocess.CompletedProcess(command, returncode, stdout_buf.text(), stderr_buf.text())
