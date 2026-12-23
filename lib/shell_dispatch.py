"""Command dispatch shared by the interactive shells."""

from __future__ import annotations

import shlex
from typing import Callable


InputFn = Callable[[str], str]
OutputFn = Callable[[str], None]
Handler = Callable[[list[str]], None]


class CommandDispatcher:
    """Run command lines through the handlers a shell provides."""

    def _handlers(self) -> dict[str, Handler]:
        raise NotImplementedError

    def dispatch(self, line: str) -> None:
        """Parse and execute a single shell command line."""
        try:
            tokens = shlex.split(line)
        except ValueError as exc:
            raise ValueError(f"Could not parse command: {exc}") from exc
        if not tokens:
            return
        cmd, *args = tokens
        handler = self._handlers().get(cmd)
        if handler is None:
            raise ValueError(f"Unknown command '{cmd}'. Type 'help' for the command list.")
        handler(args)
