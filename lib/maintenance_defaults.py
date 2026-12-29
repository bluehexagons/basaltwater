"""Shared defaults for maintenance and cleanup tasks."""

from __future__ import annotations

import os

from lib.types import BYTES_PER_GB

JOURNAL_MAX_USE = "100M"
JOURNAL_MAX_AGE = "30d"
STALE_CRASH_REPORT_MAX_AGE_DAYS = 30
CRASH_REPORT_DIRS = ("/var/crash", "/var/lib/systemd/coredump")
CRASH_REPORT_PATTERNS = (
    r"core\..+",
    r".+\.(?:crash|upload|uploaded)",
)
STORAGE_WARNING_PERCENT = 80
STORAGE_CRITICAL_PERCENT = 90

# Wait up to 5 minutes for apt/dpkg locks to be released before failing.
APT_LOCK_OPTIONS = [
    "-o", "DPkg::Lock::Timeout=300",
]

# apt-get update otherwise permits some failed indexes and stale metadata.
APT_UPDATE_OPTIONS = ["-o", "APT::Update::Error-Mode=any"]

# Keep explicit Proxmox setup and scheduled upgrades on the same APT policy.
APT_DPKG_OPTIONS = [
    "-o", "Dpkg::Options::=--force-confdef",
    "-o", "Dpkg::Options::=--force-confold",
]
APT_UPGRADE_SAFETY_OPTIONS = ["--no-remove"]

# Individual cleanup commands should never block the whole maintenance run forever.
CLEANUP_COMMAND_TIMEOUT_SECONDS = 600

# User-scoped cache maintenance runs independently from privileged host
# cleanup. Pruning commands run daily, while full cache eviction is
# reserved for these bounded size/age thresholds or low filesystem headroom.
USER_CACHE_FREE_MIN_BYTES = 2 * BYTES_PER_GB
USER_CACHE_FREE_MAX_BYTES = 8 * BYTES_PER_GB
USER_CACHE_PRESSURE_MIN_BYTES = BYTES_PER_GB // 16
# Even under pressure, leave anything used within the last day alone.
USER_CACHE_PRESSURE_MIN_IDLE_DAYS = 1
PODMAN_IMAGE_RETENTION_DAYS = 7
PODMAN_IMAGE_PRESSURE_RETENTION_DAYS = 1
PODMAN_KEEP_LABEL = "io.basaltwater.keep"
NPM_CACHE_MAX_BYTES = 2 * BYTES_PER_GB
NPM_NPX_CACHE_MAX_BYTES = BYTES_PER_GB
PIP_CACHE_MAX_BYTES = 2 * BYTES_PER_GB
GO_BUILD_CACHE_MAX_BYTES = 2 * BYTES_PER_GB
GO_MODULE_CACHE_MAX_BYTES = 5 * BYTES_PER_GB
OPENCODE_CACHE_MAX_BYTES = 2 * BYTES_PER_GB
CODEX_CACHE_MAX_BYTES = BYTES_PER_GB
STALE_USER_TOOL_CACHE_MAX_AGE_DAYS = 90
STALE_USER_TOOL_TMP_MAX_AGE_DAYS = 7
STALE_NPX_CACHE_MAX_AGE_DAYS = 30
# Compile caches of Node versions that are neither installed nor running. The
# last one used in a directory can belong to a program that embeds Node.
STALE_NODE_COMPILE_CACHE_MAX_AGE_DAYS = 7
STALE_NODE_COMPILE_CACHE_LATEST_MAX_AGE_DAYS = 30
T3_ROTATED_LOG_MAX_BYTES = BYTES_PER_GB // 4
T3_ROTATED_LOG_MAX_AGE_DAYS = 14

# Remove basaltwater-owned temp artifacts after a week. These are normally
# cleaned up on exit, but interrupted operations can leave them behind.
STALE_BASALTWATER_TMP_MAX_AGE_DAYS = 7
BASALTWATER_TMP_PATTERNS = (
    r"basaltwater_setup_build_[A-Za-z0-9_-]+",
    r"basaltwater_recall_[A-Za-z0-9_-]+",
    r"basaltwater-recall\.[A-Za-z0-9]{8}",
    r"basaltwater_deploy_[A-Za-z0-9_-]+",
    r"basaltwater_pubkey\.[A-Za-z0-9]+",
    r"basaltwater_uv_install_[a-z0-9_]{8}\.sh",
    r"basaltwater-(?:apt-security|cache-config)-[a-z0-9_]{8}",
    r"basaltwater-(?:go|godot|gogs|butler)-release-[a-z0-9_]{8}",
    r"basaltwater-(?:browser-fixtures|browser-npm|node-selection|project-node)-[a-z0-9_]{8}",
    r"basaltwater-panel-dev-[a-z0-9_]{8}",
    r"basaltwater-(?:browser|headscale|status)-profile-[A-Za-z0-9]{6}",
    r"antistatic-(?:server|db)-linux-(?:amd64|arm64)\.v[A-Za-z0-9._-]+",
)
BASALTWATER_TMP_DIRS = ("/tmp", "/var/tmp")
DEFAULT_SETUP_TMPDIR = "/var/tmp"
SETUP_STORAGE_RESERVE_MIB = 512
SETUP_STORAGE_PEAK_MIB = 512
SETUP_STORAGE_TMP_RESERVE_MIB = 64
SETUP_STORAGE_TMP_PEAK_MIB = 128
SETUP_STORAGE_MIN_INODES = 10000


def user_cache_free_target(total_bytes: int) -> int:
    """Return the free space that user caches should leave on their filesystem."""
    return min(USER_CACHE_FREE_MAX_BYTES, max(USER_CACHE_FREE_MIN_BYTES, total_bytes // 5))


def build_node_restore_marker(home: str) -> str:
    """Keep the restore record in the root-owned parent of the build home."""
    parent, name = os.path.split(home)
    return os.path.join(parent, f".{name}.restore-node")
