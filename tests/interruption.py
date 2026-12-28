"""Stop code before one chosen filesystem change, as process death would."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
import os
from unittest.mock import patch

MUTATIONS = ("fsync", "link", "mkdir", "rename", "replace", "rmdir", "unlink")


class Killed(BaseException):
    """Not an Exception, so no recovery handler can treat it as a failure."""


class Interruption:
    """Let ``allowed`` changes through and refuse every later one."""

    def __init__(self, allowed: int):
        self.allowed = allowed
        self.reached = False

    def _guard(self, function):
        def call(*args, **kwargs):
            if self.allowed == 0:
                self.reached = True
                raise Killed
            self.allowed -= 1
            return function(*args, **kwargs)
        return call

    @contextmanager
    def active(self, *others: tuple[object, str]) -> Iterator[None]:
        """Guard ``os`` changes and any other named functions a test adds."""
        with ExitStack() as stack:
            for owner, name in (*((os, name) for name in MUTATIONS), *others):
                stack.enter_context(patch.object(owner, name, self._guard(getattr(owner, name))))
            yield
