"""Sync and scrub setup steps."""

from __future__ import annotations

from .sync_steps import install_rsync
from .scrub_steps import install_par2
from .storage_ops_steps import create_storage_ops_service

__all__ = [
    'install_rsync',
    'install_par2',
    'create_storage_ops_service',
]
