"""Safe paths for nginx configuration."""

from __future__ import annotations

import posixpath
import re

from lib.validation import validate_filesystem_path


# Main content locations in Basaltwater's generated site files. Excludes
# redirects, ACME and other infrastructure locations.
GENERATED_CONTENT_LOCATIONS = r"^    location (/[A-Za-z0-9/._-]*) \{\n        (?:root|alias|proxy_pass) "


# Keep the patterns usable by both Python and Nginx's PCRE map. Both inspect
# the decoded URL path, including the deployment's mount.
IMMUTABLE_PATHS = (
    re.compile(r"/(?:_astro|_nuxt|_next/static|_app/immutable)/"),
    re.compile(r"/_immutable/[^?]+[.-][a-z0-9_-]{8,64}\.(?:js|mjs|css|wasm|woff2?|png|jpe?g|gif|webp|avif|svg)$", re.IGNORECASE | re.ASCII),
    re.compile(r"[.-](?=[a-f]*[0-9])(?=[0-9]*[a-f])[0-9a-f]{8,64}(?:\.chunk)?\.(?:js|mjs|css|woff2?|png|jpe?g|gif|webp|avif|svg)$", re.IGNORECASE | re.ASCII),
)


def immutable_asset(path: str) -> bool:
    """Would the generated static route give this path a year of immutable caching?"""
    return any(pattern.search(path) for pattern in IMMUTABLE_PATHS)


def validate_nginx_path(value: object) -> str:
    """Accept normalized absolute paths that cannot introduce nginx syntax."""
    if not isinstance(value, str):
        raise ValueError("nginx path must be a string")
    validate_filesystem_path(value)
    if (
        len(value) > 4096
        or not re.fullmatch(r"/[A-Za-z0-9/._-]*", value)
        or value.startswith('//')
        or (posixpath.normpath(value) != value.rstrip('/') and value != '/')
    ):
        raise ValueError("nginx path must be absolute, normalized, and contain only safe components")
    return value
