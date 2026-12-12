"""Load the panel's packaged classic scripts at module initialization."""

from __future__ import annotations

import base64
import hashlib
from importlib.resources import files


def script(*names: str) -> str:
    """Join a fixed sequence of independent entry points with a statement boundary."""
    assets = files("common.service_tools").joinpath("panel_assets")
    return "\n;\n".join(assets.joinpath(name).read_text(encoding="utf-8") for name in names)


def integrity(source: str) -> str:
    return "sha256-" + base64.b64encode(hashlib.sha256(source.encode("utf-8")).digest()).decode("ascii")
