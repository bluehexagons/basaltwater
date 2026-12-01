"""Read and compare Go toolchain requirements for selected-builder preflight."""

from __future__ import annotations

import os
import re
import stat


_NUMBER = r"(?:0|[1-9][0-9]{0,5})"
_VERSION = rf"1\.(?P<minor>{_NUMBER})(?:\.(?P<patch>{_NUMBER})|(?P<stage>beta|rc)(?P<sequence>{_NUMBER}))?"
_GO_DIRECTIVE = re.compile(
    rb"^[ \t]*go[ \t]+([^ \t\r\n/]+)[ \t]*(?://[^\r\n]*)?\r?$", re.MULTILINE,
)
_MODULE_FILE_LIMIT = 256 * 1024


def root_go_minimum(source_path: str) -> str | None:
    """Read only the root workspace or module directive from a pinned checkout."""
    for name in ("go.work", "go.mod"):
        try:
            descriptor = os.open(os.path.join(source_path, name), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            continue
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return None
            raw = stream.read(_MODULE_FILE_LIMIT + 1)
        match = _GO_DIRECTIVE.search(raw) if len(raw) <= _MODULE_FILE_LIMIT else None
        if match:
            version = match[1].decode("ascii", errors="replace")
            if re.fullmatch(_VERSION, version):
                return version
        return None
    return None


def _order(version: re.Match[str]) -> tuple[int, int, int]:
    minor = int(version["minor"])
    if version["stage"]:
        return minor, {"beta": 1, "rc": 2}[version["stage"]], int(version["sequence"])
    if version["patch"] is None and minor >= 21:
        # From Go 1.21 the language version sorts before its prereleases.
        return minor, 0, 0
    return minor, 3, int(version["patch"] or 0)


def check_go_minimum(minimum: str, installed: str, *, destination: str) -> None:
    """Refuse a known older Go toolchain without exposing raw probe output."""
    required = re.fullmatch(_VERSION, minimum)
    observed = re.fullmatch(rf"(?:go version )?go(?P<version>{_VERSION})(?:-[^\s]+)?(?: [^\s]+/[^\s]+)?", installed)
    if required and observed and _order(observed) < _order(required):
        raise ValueError(
            f"{destination} requires Go {minimum}. The selected builder reports Go {observed['version']}. "
            "Update Go on the builder before setup."
        )
