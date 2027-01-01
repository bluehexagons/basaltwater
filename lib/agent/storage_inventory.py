"""Bounded storage inventories and explicit guarded cleanup commands."""

from __future__ import annotations

import argparse
from collections.abc import Callable
import os
from pathlib import Path
import pwd
import re
import stat
import time

from lib.tool_results import add_json_to_leaves, exception_issue, failure, from_report, success, write_result
from lib.validation import validate_filesystem_path


_LOCAL_TYPES = frozenset(("ext2", "ext3", "ext4", "xfs", "btrfs", "f2fs", "zfs", "tmpfs", "overlay"))
_OPEN_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
SESSION_AGE_DAYS = (7, 14, 30)
HOST_STORAGE_ROOTS = {
    "t3_logs": ".t3/userdata/logs",
    "codex_packages": ".codex/packages",
    "claude_releases": ".local/share/claude/versions",
    "antigravity_runtime": ".t3/tools/antigravity-acp",
    "browser_cache": ".cache/ms-playwright",
    "npm_cache": ".npm",
    "yarn_cache": ".yarn/berry",
    "t3_scratch": ".t3/scratch",
    "workspace": "repos",
}
_HOST_ENTRY_LIMIT = 500_000
_HOST_SCAN_SECONDS = 5
_ROOTS = (
    (".cache", "tool-caches", "Rebuildable caches; inspect the largest child and check active tools before choosing a native cleanup command."),
    (".npm", "npm-cache", "Downloaded packages, npx installs and logs; cleaning costs future downloads. Preserve npm configuration."),
    (".yarn/berry/cache", "yarn-archives", "Package archives shared by Yarn 2+ projects. Offline installs and running Plug'n'Play projects read them. Preview daily retention with basaltw agent storage downloads."),
    (".yarn/berry/metadata", "yarn-metadata", "Registry metadata Yarn reads when it resolves new or changed dependencies. Installs from an unchanged lockfile work without it, so evict it before archives."),
    (".yarn/berry/index", "yarn-file-store", "Files hard-linked into projects that use nmMode hardlinks-global. Deleting them here frees no space while a project still links them."),
    (".amplify", "installed-software", "AWS Amplify CLI: installed programs and libraries, not a cache. Its admin directory can hold sign-in tokens. Update or uninstall with the Amplify CLI; do not delete parts of it to free space."),
    (".local/share/pnpm/store", "pnpm-store", "Shared package store; use the installed package manager and account for active installs and offline dependencies."),
    (".local/share/basaltwater/worktrees", "managed-worktrees", "Basaltwater-owned worktrees: inspect workspace status and preview workspace remove; preserve dirty/unmerged/unowned work and ignored evidence. T3 owns its separate worktrees."),
    (".config/basaltwater/build-setups", "build-setup-attempts", "Selected-builder setup attempts. Each new --build-on setup and daily user cache maintenance archive older attempts without their sources and bundles. Never delete an attempt that an unfinished setup.json names."),
    (".config/basaltwater/build-cache", "build-cache", "Finished --build-on builds that another deployment of the same commit can reuse. Deployments and daily user cache maintenance remove old ones. Deleting it only costs a new build."),
    (".local/state/basaltwater/agent-backups", "agent-backups", "Recovery snapshots: use managed agent maintenance and preserve the selected rollback and running executables; age alone does not establish redundancy."),
    (".nvm/versions/node", "node-runtimes", "Check active processes, nvm aliases, project .nvmrc/.node-version/package engines and per-version global packages before approved nvm uninstall of an exact unused version."),
    (".nvm/.cache", "node-downloads", "Preview daily archive retention with basaltw agent storage downloads. Preserve installed versions and current or rollback downloads."),
    ("go/pkg/mod", "go-modules", "Module downloads can include active Go toolchains. Check go env GOMODCACHE/GOTOOLCHAIN and project/offline dependencies; build-cache cleanup does not authorize go clean -modcache."),
    (".local/share/containers/storage", "container-storage", "Preview agent storage clean-podman for old unused testing images (including tagged images) and abandoned Buildah builders. Reuse compatible images; preserve active work, ordinary containers and volumes; never remove overlay storage directly."),
    (".local/share/godot/export_templates", "godot-templates", "Preserve versions required by project toolchain locks and exports; these are installed templates, not redundant download archives."),
    (".local/share/basaltwater/t3code", "t3-launcher", "Unused npm copy of T3 from before T3 managed its own runtime. T3 setup removes it unless a process still runs from it or its files were changed."),
    (".local/share/basaltwater/evidence", "development-evidence", "Review and curate project evidence with provenance before selecting removals; preserve milestone captures and verification records."),
    (".local/state/basaltwater/development-artifacts", "development-artifacts", "Retained command logs and screenshot derivatives; review completed bundles and preserve active handoffs before removal."),
    (".local/state/basaltwater/desktop-artifacts", "desktop-artifacts", "Review completed bundles and preserve observations, receipts and media referenced by run ledgers or reports."),
    (".local/state/basaltwater/desktop-evidence", "desktop-recorders", "Preserve active recorders and completed evidence still needed by a run ledger or report."),
    (".local/state/basaltwater/playwright-mcp", "browser-evidence", "Browser captures can document project history; inspect retention and active browser output paths before curating exact old evidence."),
    (".local/state/basaltwater/browser-tests", "browser-test-evidence", "Review completed browser test runs and referenced screenshots, traces and summaries. Preserve active runs and evidence used in reports. The browser test runner deletes run-* directories older than 14 days and keeps the newest ten; rename one to keep it."),
    (".local/state/basaltwater", "other-basaltwater-state", "Other private state excluding separately measured directories. Check ownership, live work and recovery needs before reviewing old qualification bundles. Never purge the state root."),
    (".local/share/Trash/files", "trash", "User-discarded files may still be valuable; review retention before permanently deleting selected old items."),
    (".codex/packages/standalone/releases", "codex-releases", "Preserve the active release and rollback; use managed retention, never delete the whole Codex directory."),
    (".codex/cache", "codex-cache", "Protected agent directory: use managed maintenance; ordinary task write grants cannot include it."),
    (".codex/tmp", "codex-temporary", "Protected agent directory: stale entries need managed maintenance and active-process checks."),
    (".codex/sessions", "codex-sessions", "Preserve resumable sessions. Review app-owned retention and selected handoffs; never bulk-delete transcripts based on age."),
    (".codex/archived_sessions", "archived-sessions", "Archived does not mean disposable; verify supported app removal and resume dependencies before proposing reclamation."),
    (".local/share/claude/versions", "claude-releases", "Claude Code's installer prunes on update, keeping the launcher's release, running releases and the two newest. Update with basaltw agent update --tool claude; never delete the launcher's release or the directory."),
    (".claude/projects", "claude-sessions", "Resumable transcripts, subagent logs, spilled tool output and per-project memory. Claude Code sweeps transcripts after cleanupPeriodDays (default 30) and keeps memory; preview claude purge --dry-run for one project instead of deleting files."),
    (".claude/file-history", "claude-checkpoints", "Pre-edit snapshots for checkpoint restore, swept with transcripts after cleanupPeriodDays. Removing them loses rewind for those sessions."),
    (".gemini/antigravity-cli/conversations", "antigravity-sessions", "Resumable Antigravity CLI conversations. Use agy conversations list, clean ... --dry-run, or compact --dry-run instead of deleting files directly."),
    (".gemini/antigravity-cli/brain", "antigravity-artifacts", "Antigravity CLI conversation artifacts and scratch files; agy conversations clean keeps artifacts intact, so review references before retiring old entries."),
    (".gemini/antigravity-cli/cache", "antigravity-cache", "Antigravity CLI cache; verify no active agy session before clearing rebuildable cache data."),
    (".gemini/antigravity-cli/log", "antigravity-logs", "Antigravity CLI logs; check active sessions and preserve recent logs needed for diagnosis."),
    (".gemini/antigravity-cli/crashes", "antigravity-crashes", "Antigravity CLI crash dumps; review before removing."),
    (".t3/userdata/providers/antigravity", "antigravity-t3-profiles", "Per-instance T3 Antigravity profiles (isolated GEMINI_HOME) holding credentials, settings, conversations, brain artifacts and logs under antigravity-acp. Never delete while enabled; sign out in T3 provider settings and inspect threads through T3 Code."),
    (".t3/userdata/antigravity-tmp", "antigravity-t3-temp", "Legacy T3 Antigravity temporary runtime directories; verify no active Antigravity session references them."),
    (".t3/tools/antigravity-acp", "antigravity-runtime", "Shared T3-managed Antigravity runtime. Update or remove through T3 Code provider settings after disabling Antigravity instances."),
    (".t3/tools/cloudflared", "t3-downloads", "T3 Code manages cloudflared downloads. Only T3 can determine current, staged and rollback requirements. Inventory only."),
    (".t3/runtime/versions", "t3-runtimes", "Preserve the active runtime, rollback and all process references; use managed retention."),
    (".t3/userdata/logs", "t3-logs", "Prefer old numbered rotations; preserve current logs, sessions, attachments and application state."),
    (".t3/userdata/attachments", "session-attachments", "Preserve attachments referenced by sessions and visual development history; use app-managed retention."),
    (".t3/scratch", "t3-scratch", "Check task ownership and running work before selecting abandoned scratch data."),
    ("repos", "project-checkouts", "Preserve source and Git data. Drill into the largest projects to investigate node_modules, .venv, .next, target or build output; verify generated and unused before proposing cleanup."),
    (".t3/worktrees", "task-worktrees", "Preserve unfinished work and branches. Use managed workspace ownership and integration checks; never delete the worktree directory wholesale."),
    ("/tmp", "temporary", "Temporary names and old timestamps do not prove abandonment; inspect owner and live references."),
    ("/var/tmp", "temporary", "Persistent temporary data can belong to running jobs; prefer existing retention policies."),
    ("/var/cache/apt/archives", "apt-downloads", "Downloaded package archives only; package cleanup requires separate administrator authorization."),
    ("/var/cache/pacman/pkg", "pacman-downloads", "Use the CachyOS package-cache preview to distinguish protected rollback versions, recent downloads and transaction-owned entries from eligible archives."),
    ("/var/log/journal", "journal", "Evidence retention requires an operator decision; do not truncate active logs."),
)

_CACHE_REVIEWS = {
    "npm-content": {
        "check": "Inspect exact _cacache metadata and active package managers. npm cache verify garbage-collects data and is a mutation, not a read-only check.",
        "preserve": "Keep npm configuration and active npx installations. Within approved scope use npm --cache /exact/cache cache clean --force for content-cache eviction.",
        "cost": "Later installs download packages again; offline installation can be affected.",
    },
    "go-build": {
        "check": "Preview basaltw agent storage clean-go-build --json; within approved cleanup scope add --apply. It checks builds and distinguishes verified waiting go run wrappers.",
        "preserve": "Keep module downloads, source and running programs; do not add -modcache.",
        "cost": "Later builds recompile.",
    },
    "playwright-browsers": {
        "check": "Preview managed revision retention with basaltw agent storage downloads. Check project registrations, installed dependencies and active browser/MCP references.",
        "preserve": "Keep the latest testing browsers AND older revisions required by installed projects or managed tooling; revision age alone is insufficient.",
        "cost": "Removed browser payloads require downloads; different Playwright packages can require different revisions.",
    },
    "yarn-archives": {
        "check": "Preview basaltw agent storage downloads. It matches Yarn 2+ archives to yarn.lock files below home and checks running Yarn processes. Yarn 1 keeps a separate cache in ~/.cache/yarn, which has no automatic retention.",
        "preserve": "Keep archives that a project's yarn.lock names; offline installs fail when one is missing. Projects on another account or an unscanned path are not detected.",
        "cost": "Yarn downloads removed archives again when a project needs them.",
    },
    "yarn-metadata": {
        "check": "Check for running Yarn processes and for enableOfflineMode in .yarnrc.yml, which resolves from this metadata without the network.",
        "preserve": "Keep package archives and Yarn configuration; only the metadata directory is disposable.",
        "cost": "Yarn requests package metadata again the next time it resolves a dependency.",
    },
    "project-toolchain": {
        "check": "The directory name suggests a toolchain cache. Read its project's installer and version/checksum lock; distinguish downloaded archives, installed executables/templates and retained evidence.",
        "preserve": "Keep required installed tools and templates. Before removing duplicate archives, verify checksums, active use, a retained copy and the installer's restore behavior.",
        "cost": "Installers may download missing archives again even when extracted tools remain; equal sizes do not prove duplicate content.",
    },
}


def _cache_convention(path: str, home: str) -> str | None:
    """Recognize conventional cache roots, not deletion eligibility or versions."""
    target = Path(path)
    if target in (Path(home) / ".npm", Path(home) / ".npm/_cacache"):
        return "npm-content"
    if target in (Path(home) / ".yarn/berry/cache", Path(home) / ".cache/yarn"):
        return "yarn-archives"
    if target == Path(home) / ".yarn/berry/metadata":
        return "yarn-metadata"
    if target.parent != Path(home) / ".cache":
        return None
    if target.name == "go-build":
        return "go-build"
    if target.name == "ms-playwright":
        return "playwright-browsers"
    if target.name.endswith("-toolchain"):
        return "project-toolchain"
    return None


def _inspection_context(proc_root: str = "/proc") -> dict:
    """Describe this observer's numeric IDs and proc view, never infer host IDs."""
    result = {"uid": os.getuid(), "effective_uid": os.geteuid(),
              "gid": os.getgid(), "effective_gid": os.getegid(),
              "ownership_scope": "observer_user_namespace",
              "uid_map_to_parent": None, "gid_map_to_parent": None,
              "proc_self_pid_matches": None, "issues": []}
    for name in ("uid", "gid"):
        try:
            with open(os.path.join(proc_root, "self", name + "_map"), encoding="ascii") as stream:
                data = stream.read(4097)
            mappings = [list(map(int, line.split())) for line in data.splitlines()]
            if (len(data) > 4096 or not mappings or any(
                    len(row) != 3 or min(row) < 0 or row[2] == 0 for row in mappings)):
                raise ValueError("Invalid ID map")
            result[name + "_map_to_parent"] = mappings
        except (OSError, ValueError, UnicodeError):
            result["issues"].append(name + "_map_unavailable")
    try:
        result["proc_self_pid_matches"] = int(os.readlink(os.path.join(proc_root, "self"))) == os.getpid()
    except (OSError, ValueError):
        result["issues"].append("proc_self_pid_unavailable")
    return result


def _mounts() -> dict[str, str]:
    """Read only mount paths/types; never publish mount sources or options."""
    with open("/proc/self/mountinfo", encoding="utf-8") as stream:
        data = stream.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024:
        raise ValueError("Mount inventory exceeds limit")
    mounts = {}
    for line in data.splitlines():
        fields = line.split()
        separator = fields.index("-")
        path = re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), fields[4])
        mounts[path] = fields[separator + 1]
    return mounts


def _mount_for(path: str, mounts: dict[str, str]) -> str | None:
    ancestors = [mount for mount in mounts if path == mount or path.startswith(mount.rstrip("/") + "/")]
    return max(ancestors, key=len, default=None)


def _local(path: str, mounts: dict[str, str]) -> bool:
    mount = _mount_for(path, mounts)
    return mount is not None and mounts[mount] in _LOCAL_TYPES


def large_file_directories(username: str, mounts: dict[str, str] | None = None) -> list[str]:
    """Return the directories that --storage-use made on data disks for this account."""
    try:
        mounts = _mounts() if mounts is None else mounts
    except (OSError, ValueError, IndexError):
        return []
    # A stalled network mount must not delay the summary.
    disks = sorted(path for path, kind in mounts.items() if kind in {"ext4", "xfs", "btrfs"})
    return [os.path.join(disk, username) for disk in disks
            if os.path.isdir(os.path.join(disk, ".basaltwater", "home", username))
            and os.access(os.path.join(disk, username), os.W_OK)]


def _open_directory(path: str) -> int:
    """Walk every component with no-follow descriptors, including ancestors."""
    parts = Path(path).parts[1:]
    traverse = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    descriptor = os.open("/", traverse if parts else _OPEN_DIRECTORY)
    try:
        for index, part in enumerate(parts):
            child = os.open(part, _OPEN_DIRECTORY if index == len(parts) - 1 else traverse, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


class _LimitReached(Exception):
    pass


def _session_state_files(home: str, mounts: dict[str, str]) -> dict:
    """Stat a bounded directory listing; never open session databases or WALs."""
    result = {"files": [], "issues": []}

    def issue(code: str) -> None:
        if code not in result["issues"]:
            result["issues"].append(code)

    sqlite_suffixes = (".sqlite", ".sqlite-wal", ".sqlite-shm")
    antigravity_dbs = frozenset((
        "conversation_summaries.db",
        "conversation_summaries.db-wal",
        "conversation_summaries.db-shm",
    ))
    for relative, exact_names in (
        (".codex", None),
        (".t3/userdata", None),
        (".gemini/antigravity-cli", antigravity_dbs),
    ):
        directory = os.path.join(home, relative)
        if not _local(directory, mounts):
            issue("session_state_filesystem_unavailable")
            continue
        try:
            descriptor = _open_directory(directory)
        except FileNotFoundError:
            continue
        except OSError:
            issue("session_state_metadata_unavailable")
            continue
        try:
            with os.scandir(descriptor) as entries:
                for index, entry in enumerate(entries):
                    if index >= 1024:
                        issue("session_state_listing_limit")
                        break
                    if exact_names is not None:
                        if entry.name not in exact_names:
                            continue
                    elif not entry.name.endswith(sqlite_suffixes):
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        issue("session_state_metadata_unavailable")
                        continue
                    if stat.S_ISREG(info.st_mode):
                        result["files"].append({"path": os.path.join(directory, entry.name),
                            "allocated_bytes": info.st_blocks * 512, "apparent_bytes": info.st_size,
                            "owner_uid": info.st_uid, "mtime": info.st_mtime,
                            "retention": "Protected app state; age and size do not authorize deletion, SQL edits, truncation or vacuum."})
        except OSError:
            issue("session_state_metadata_unavailable")
        finally:
            os.close(descriptor)
    result["files"].sort(key=lambda row: (-row["allocated_bytes"], row["path"]))
    return result


def _scan(path: str, mounts: dict[str, str], budget: dict, *, entry_limit: int, now: float,
          age_days: tuple[int, ...] = (), exclude_children: frozenset[str] = frozenset(),
          on_file: Callable[[str, os.stat_result], None] | None = None) -> dict:
    result = {"path": path, "status": "unavailable", "allocated_bytes": 0, "apparent_bytes": 0,
              "files": 0, "older_than_30_days_bytes": 0, "newest_file_mtime": None,
              "owner_uid": None, "other_owner_entries": 0, "hardlinked_files": 0,
              "is_mountpoint": path in mounts,
              "issues": [], "largest_children": []}
    if age_days:
        result["age_bytes"] = dict.fromkeys(age_days, 0)
    if not _local(path, mounts):
        result["issues"] = ["nonlocal_or_unknown_filesystem"]
        return result
    seen = set()
    children: dict[str, int] = {}
    legacy_desktop_bundles: set[str] = set()
    visited = 0

    def issue(code: str) -> None:
        if code not in result["issues"]:
            result["issues"].append(code)

    def walk(descriptor: int, current: str, group: str, depth: int) -> None:
        nonlocal visited
        with os.scandir(descriptor) as entries:
            for entry in entries:
                if budget["entries"] <= 0 or visited >= entry_limit or time.monotonic() >= budget["deadline"]:
                    issue("scan_limit_reached")
                    raise _LimitReached
                budget["entries"] -= 1
                visited += 1
                if depth == 0 and entry.name in exclude_children:
                    continue
                target = os.path.join(current, entry.name)
                if target in mounts:
                    issue("nested_mounts_skipped")
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISLNK(info.st_mode):
                        issue("symlinks_skipped")
                        continue
                    if info.st_dev != device:
                        issue("nested_mounts_skipped")
                        continue
                    if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                        issue("special_files_skipped")
                        continue
                    # The device check above confines this scan to one filesystem.
                    if info.st_ino in seen:
                        continue
                    seen.add(info.st_ino)
                    bucket = group or (target if stat.S_ISDIR(info.st_mode) else path)
                    allocated = info.st_blocks * 512
                    if (path == "/tmp" and depth == 0 and stat.S_ISDIR(info.st_mode)
                            and info.st_uid == os.geteuid() and re.fullmatch(r"basaltwater-qa-[a-z0-9_]{8}", entry.name)):
                        legacy_desktop_bundles.add(target)
                    result["allocated_bytes"] += allocated
                    result["apparent_bytes"] += info.st_size
                    children[bucket] = children.get(bucket, 0) + allocated
                    if info.st_uid != result["owner_uid"]:
                        result["other_owner_entries"] += 1
                    if stat.S_ISREG(info.st_mode):
                        if on_file is not None:
                            on_file(entry.name, info)
                        result["files"] += 1
                        result["hardlinked_files"] += int(info.st_nlink > 1)
                        result["newest_file_mtime"] = max(result["newest_file_mtime"] or 0, info.st_mtime)
                        if info.st_mtime < now - 30 * 86400:
                            result["older_than_30_days_bytes"] += allocated
                        for days in age_days:
                            if info.st_mtime < now - days * 86400:
                                result["age_bytes"][days] += allocated
                    elif depth >= 24:
                        issue("depth_limit_reached")
                    else:
                        child = os.open(entry.name, _OPEN_DIRECTORY, dir_fd=descriptor)
                        try:
                            opened = os.fstat(child)
                            if not os.path.samestat(opened, info):
                                issue("changed_during_scan")
                            else:
                                walk(child, target, bucket, depth + 1)
                        finally:
                            os.close(child)
                except OSError:
                    issue("unreadable_or_changed_entries")

    try:
        descriptor = _open_directory(path)
    except FileNotFoundError:
        result["status"] = "absent"
        return result
    except OSError:
        result["issues"] = ["unreadable_or_symlink_path"]
        return result
    try:
        info = os.fstat(descriptor)
        device = info.st_dev
        result["owner_uid"] = info.st_uid
        try:
            walk(descriptor, path, "", 0)
        except _LimitReached:
            pass
        except OSError:
            issue("unreadable_or_changed_entries")
        incomplete = {"scan_limit_reached", "depth_limit_reached", "unreadable_or_changed_entries", "changed_during_scan"}
        result["status"] = "partial" if incomplete.intersection(result["issues"]) else "measured"
        result["largest_children"] = [{"path": key, "allocated_bytes": size}
            for key, size in sorted(children.items(), key=lambda item: (-item[1], item[0]))[:8]]
        if path == "/tmp":
            result["legacy_desktop_artifacts"] = {
                "directories": len(legacy_desktop_bundles),
                "allocated_bytes": sum(children[bundle] for bundle in legacy_desktop_bundles),
                "retention": "Legacy bundle names may serve saved run reports. Check references and preserve needed evidence on durable storage before reviewed cleanup.",
            }
        return result
    finally:
        os.close(descriptor)


def _release_count(packages: str, mounts: dict[str, str]) -> int | None:
    """Avoid an unbounded listing or a retention preview through a skipped mount."""
    standalone = os.path.join(packages, "standalone")
    releases = os.path.join(standalone, "releases")
    if not _local(packages, mounts) or any(
        mount == standalone or mount.startswith(standalone + "/") for mount in mounts
    ):
        return None
    try:
        descriptor = _open_directory(releases)
    except FileNotFoundError:
        return 0
    except OSError:
        return None
    try:
        count = 0
        with os.scandir(descriptor) as entries:
            for index, entry in enumerate(entries):
                if index >= 1024:
                    return None
                count += int(entry.is_dir(follow_symlinks=False))
        return count
    except OSError:
        return None
    finally:
        os.close(descriptor)


def inspect_host_storage(home: str) -> dict:
    """Measure regular files once for doctor, saved readiness and support snapshots."""
    validate_filesystem_path(home)
    home = os.path.abspath(home)
    paths = {name: os.path.join(home, relative) for name, relative in HOST_STORAGE_ROOTS.items()}
    try:
        mounts = _mounts()
    except (OSError, ValueError, IndexError):
        mounts = {}
    release_count = _release_count(paths["codex_packages"], mounts)
    now = time.time()
    budget = {"entries": _HOST_ENTRY_LIMIT, "deadline": time.monotonic() + _HOST_SCAN_SECONDS}
    sizes = {}
    statuses = {}
    scan_limits = {}
    log_stats = {}
    for name, path in paths.items():
        size = rotated = 0

        def count_file(filename: str, info: os.stat_result) -> None:
            nonlocal size, rotated
            size += info.st_size
            if name == "t3_logs" and filename.rsplit(".", 1)[-1].isdigit():
                rotated += 1

        # Keep small diagnostics ahead of the potentially much larger workspace.
        row = _scan(path, mounts, budget, entry_limit=_HOST_ENTRY_LIMIT, now=now, on_file=count_file)
        statuses[name] = row["status"]
        if "scan_limit_reached" in row["issues"]:
            scan_limits[name] = "entries" if budget["entries"] <= 0 else "time"
        sizes[name] = None if row["status"] == "unavailable" else size
        if name == "t3_logs":
            log_stats = {"current_files": row["files"] - rotated, "rotated_files": rotated,
                         "newest_file_mtime": row["newest_file_mtime"]}
    return {"paths": paths, "size_bytes": sizes, "size_status": statuses, "scan_limits": scan_limits,
            "codex_release_count": release_count, "t3_log_metadata": log_stats}


def inspect_session_storage(home: str) -> dict:
    """Measure fixed Codex, Claude Code and Antigravity CLI transcript roots and app state, without reading their contents."""
    try:
        mounts = _mounts()
    except (OSError, ValueError, IndexError):
        return {"transcripts": [], "state_bytes": None, "partial": True}
    now = time.time()
    budget = {"entries": 20_000, "deadline": time.monotonic() + 5}
    transcripts = []
    for label, relative in (("Saved Codex sessions", ".codex/sessions"),
                            ("Archived Codex sessions", ".codex/archived_sessions"),
                            ("Saved Claude Code sessions", ".claude/projects"),
                            ("Saved Antigravity CLI sessions", ".gemini/antigravity-cli/conversations")):
        row = _scan(os.path.join(home, relative), mounts, budget, entry_limit=10_000,
                    now=now, age_days=SESSION_AGE_DAYS)
        transcripts.append({**row, "label": label})
    state = _session_state_files(home, mounts)
    return {"transcripts": transcripts,
            "state_bytes": sum(row["allocated_bytes"] for row in state["files"]),
            "partial": bool(state["issues"] or any(row["issues"] for row in transcripts))}


def inspect_storage(*, home: str | None = None, paths: list[str] | None = None,
                    max_entries: int = 250000, timeout: int = 20) -> dict:
    """Measure fixed local candidates with a shared entry/time budget; never sum overlapping roots."""
    if type(max_entries) is not int or not 1 <= max_entries <= 2000000 or type(timeout) is not int or not 1 <= timeout <= 60:
        raise ValueError("Use 1-2000000 entries and a 1-60 second timeout")
    home = os.path.abspath(home or pwd.getpwuid(os.geteuid()).pw_dir)
    validate_filesystem_path(home, must_exist=True)
    if paths is not None and (not paths or len(paths) > 8):
        raise ValueError("Select one to eight directories")
    if paths:
        for path in paths:
            validate_filesystem_path(path)
            if not os.path.isabs(path) or os.path.normpath(path) != path:
                raise ValueError("Storage paths must be absolute and normalized")
    result = {"read_only": True, "candidates": [], "filesystems": [], "issues": [], "cleanup_conventions": {},
              "inspection_context": _inspection_context(),
              "limits": {"max_entries": max_entries, "timeout_seconds": timeout},
              "notes": ["Allocated bytes are observed usage, not guaranteed reclaimable space.",
                        "Partial sizes are lower bounds; missing evidence is not zero usage.",
                        "Child sizes are included in their parent; hardlinks, shared/reflink extents and overlapping requested paths must not be summed as savings.",
                        "Old timestamps do not prove disuse. Recheck ownership, active work and retention before any cleanup."]}
    try:
        mounts = _mounts()
    except (OSError, ValueError, IndexError):
        result["issues"].append("mount_inventory_unavailable")
        return result
    budget = {"entries": max_entries, "deadline": time.monotonic() + timeout}
    if not paths:
        result["session_state"] = _session_state_files(home, mounts)
    targets = [(path, "selected", "Operator-selected path; inspect retention and active users before cleanup.") for path in dict.fromkeys(paths)] if paths else [
        (path if path.startswith("/") else os.path.join(home, path), category, caution) for path, category, caution in _ROOTS]
    data_disks = large_file_directories(os.path.basename(home), mounts)
    for path in dict.fromkeys(("/", home, "/tmp", "/var/tmp", *data_disks)):
        mount = _mount_for(path, mounts)
        if mount is None or mounts[mount] not in _LOCAL_TYPES:
            continue
        try:
            descriptor = _open_directory(path)
            try:
                usage = os.fstatvfs(descriptor)
            finally:
                os.close(descriptor)
        except OSError:
            if path in ("/", home):
                result["issues"].append("filesystem_capacity_unavailable")
            continue
        result["filesystems"].append({"path": path, "mount": mount, "filesystem_type": mounts[mount],
            "total_bytes": usage.f_blocks * usage.f_frsize,
            "used_bytes": (usage.f_blocks - usage.f_bfree) * usage.f_frsize,
            "free_bytes": usage.f_bavail * usage.f_frsize,
            "free_inodes": usage.f_favail, "total_inodes": usage.f_files})
    now = time.time()
    # Large toolchains can otherwise exhaust the budget before worktrees
    # and temporary directories get a single observation.
    reserve = min(2000, max_entries // len(targets)) if targets and not paths else 0
    for index, (path, category, caution) in enumerate(targets):
        remaining_roots = len(targets) - index - 1
        limit = max_entries if paths else min(50000, budget["entries"] - remaining_roots * reserve)
        excluded = frozenset()
        if category == "other-basaltwater-state":
            excluded = frozenset(os.path.basename(child) for child, _, _ in targets if os.path.dirname(child) == path)
        record = _scan(path, mounts, budget, entry_limit=limit, now=now, exclude_children=excluded)
        record.update(category=category, retention=caution)
        if category == "t3-downloads":
            record.update(owner="T3 Code", cleanup_status="owner_managed")
        if record["status"] in ("measured", "partial"):
            for item in (record, *record["largest_children"]):
                convention = _cache_convention(item["path"], home)
                if convention:
                    item["cleanup_convention"] = convention
                    result["cleanup_conventions"][convention] = _CACHE_REVIEWS[convention].copy()
        result["candidates"].append(record)
    result["candidates"].sort(key=lambda row: (-row["allocated_bytes"], row["path"]))
    result["limits"]["entries_examined"] = max_entries - budget["entries"]
    return result


def _summarize_inventory(result: dict) -> dict:
    """Reduce presentation only, retaining incomplete coverage and retention guidance."""
    summary = {**result, "view": "summary", "candidates": []}
    summary["absent_candidates_omitted"] = sum(row["status"] == "absent" and row["category"] != "selected" for row in result["candidates"])
    fields = ("path", "category", "status", "allocated_bytes", "issues", "retention", "cleanup_convention",
              "legacy_desktop_artifacts", "owner", "cleanup_status")
    for row in result["candidates"]:
        if row["status"] == "absent" and row["category"] != "selected":
            continue
        item = {key: row[key] for key in fields if key in row}
        children = row["largest_children"]
        item["largest_children"] = children[:3]
        item["ranked_children_omitted"] = max(0, len(children) - 3)
        summary["candidates"].append(item)
    if "session_state" in result:
        state = result["session_state"]
        summary["session_state"] = {**state,
            "files": [{key: value for key, value in row.items() if key != "retention"} for row in state["files"]],
            "retention": sorted({row["retention"] for row in state["files"]}),
        }
    return summary


def add_storage_parser(commands: argparse._SubParsersAction) -> None:
    parser = commands.add_parser("storage", help="Inspect storage and preview or apply bounded cache/generated-output cleanup")
    actions = parser.add_subparsers(dest="agent_storage_command", required=True)
    register = actions.add_parser("register-artifact", help="Create a private directory for disposable output")
    register.add_argument("--keep-days", type=int, default=7, help="Minimum retention in days (1-90, default 7)")
    actions.add_parser("list-artifacts", help="List disposable directories and earliest cleanup times")
    keep = actions.add_parser("keep-artifact", help="Cancel one registration without deleting files")
    keep.add_argument("id", metavar="ID", help="Artifact ID returned by register-artifact")
    remove = actions.add_parser("remove-artifact", help="Remove one registered disposable directory immediately")
    remove.add_argument("id", metavar="ID", help="Artifact ID returned by register-artifact")
    lifespan = actions.add_parser("lifespan", help="Set when an existing directory can be removed: after a date or a written condition")
    rules = lifespan.add_subparsers(dest="lifespan_command", required=True)
    put = rules.add_parser("set", help="Save or replace the lifespan of one directory in your home")
    put.add_argument("path", metavar="ABSOLUTE_DIRECTORY")
    rule = put.add_mutually_exclusive_group(required=True)
    rule.add_argument("--days", type=int, help="Remove after this many days without changes (1-3650)")
    rule.add_argument("--until", metavar="YYYY-MM-DD", help="Keep through this date, then remove")
    rule.add_argument("--when", metavar="CONDITION", help="Keep until this written condition is met. An agent decides with 'lifespan met'")
    put.add_argument("--note", help="What the directory holds or who needs it")
    rules.add_parser("list", help="List lifespans, with those needing a decision first")
    met = rules.add_parser("met", help="Record that a written condition is met. Daily cleanup removes the directory a day later")
    met.add_argument("path", metavar="ABSOLUTE_DIRECTORY")
    met.add_argument("--evidence", required=True, help="What shows the condition is met")
    forget = rules.add_parser("clear", help="Forget a lifespan and keep the directory")
    forget.add_argument("path", metavar="ABSOLUTE_DIRECTORY")
    end = rules.add_parser("clean", help="Preview directories whose lifespan ended. Remove them only with --apply")
    end.add_argument("--apply", action="store_true", help="Remove them now instead of waiting for daily cleanup")
    inspect = actions.add_parser("inspect", help="Measure caches, temporary data and project artifacts without deleting")
    inspect.add_argument("--path", action="append", help="Inspect one exact absolute directory instead of default candidates; repeat up to eight times")
    inspect.add_argument("--max-entries", type=int, default=250000)
    inspect.add_argument("--timeout", type=int, default=20, help="Shared scan budget in seconds (1-60)")
    inspect.add_argument("--summary", action="store_true", help="Omit absent default roots and detailed file metrics; retain selected paths, issues, retention and three ranked children per root")
    project = actions.add_parser("project", help="Inspect project cleanup rules and artifacts without running scripts")
    project.add_argument("repository", metavar="ABSOLUTE_PROJECT")
    project.add_argument("--policy", default=".basaltwater/cleanup.json", help="Literal project-relative JSON policy path; existing project conventions take precedence")
    project.add_argument("--max-entries", type=int, default=50000)
    project.add_argument("--timeout", type=int, default=10)
    clean = actions.add_parser("clean-generated", help="Preview one declared generated-output rule; delete only with --apply")
    clean.add_argument("repository", metavar="ABSOLUTE_PROJECT")
    clean.add_argument("--rule", required=True, help="Exact generated rule name in the reviewed project policy")
    clean.add_argument("--policy", default=".basaltwater/cleanup.json", help="Literal project-relative policy path")
    mode = clean.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Preview without deleting (default)")
    mode.add_argument("--apply", action="store_true", help="Remove the rule's generated directories after preflight")
    clean.add_argument("--expected-revision", metavar="REVISION",
                       help="Require a matching content preview when applying a dependency rule")
    clean.add_argument("--json", action="store_true", help="Emit one JSON result object")
    actions.add_parser("downloads", help="Preview daily retention for Playwright, NVM, npx, Node compile and Yarn caches without deleting files")
    go = actions.add_parser("clean-go-build", help="Preview native Go build-cache cleanup with active-build checks")
    go.add_argument("--apply", action="store_true", help="Execute go clean -cache within authorized cleanup scope")
    podman = actions.add_parser("clean-podman", help="Preview age-limited unused test images and abandoned Buildah builders")
    mode = podman.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Preview without deleting (default)")
    mode.add_argument("--apply", action="store_true", help="Remove eligible abandoned builders and prune unused images, including tagged images")
    add_json_to_leaves(parser, default=True)


def _run_lifespan(args: argparse.Namespace) -> int:
    from lib.agent import lifespans

    home = pwd.getpwuid(os.geteuid()).pw_dir
    if args.lifespan_command == "set":
        return write_result(success(**lifespans.set_lifespan(
            home, args.path, days=args.days, until=args.until, when=args.when, note=args.note)))
    if args.lifespan_command == "met":
        return write_result(success(**lifespans.meet_lifespan(home, args.path, args.evidence)))
    if args.lifespan_command == "clear":
        return write_result(success(**lifespans.clear_lifespan(home, args.path)))
    if args.lifespan_command == "list":
        return write_result(success(**lifespans.list_lifespans(home)))
    from lib.cleanup_paths import process_uses_path

    unseen: list[bool] = []
    result = lifespans.clean_lifespans(home, apply=args.apply, busy=lambda path: process_uses_path(
        path, include_open_files=True, on_incomplete=lambda: unseen.append(True)))
    result["process_coverage"] = "partial" if unseen else "complete"
    failed = any(item["status"] == "failed" for item in result["items"])
    if args.apply and failed:
        result.update(stage="lifespan_clean", effect="partial")
    return write_result(from_report(result, ok=not failed, issue="cleanup_failed",
                                    error="Inspect the failed items and any recovery_path"))


def run_storage_command(args: argparse.Namespace) -> int:
    try:
        if args.agent_storage_command == "lifespan":
            return _run_lifespan(args)
        if args.agent_storage_command in ("register-artifact", "list-artifacts", "keep-artifact", "remove-artifact"):
            from lib.agent.disposable_artifacts import keep_artifact, list_artifacts, register_artifact, remove_artifact

            home = pwd.getpwuid(os.geteuid()).pw_dir
            if args.agent_storage_command == "register-artifact":
                result = register_artifact(home, args.keep_days)
                return write_result(success(**result))
            if args.agent_storage_command == "keep-artifact":
                result = keep_artifact(home, args.id)
                return write_result(success(**result))
            if args.agent_storage_command == "remove-artifact":
                from lib.cleanup_paths import process_uses_path

                unseen: list[bool] = []
                result = remove_artifact(
                    home, args.id,
                    busy=lambda path: process_uses_path(
                        path, include_open_files=True, on_incomplete=lambda: unseen.append(True),
                    ),
                )
                result["process_coverage"] = "partial" if unseen else "complete"
                if not result["removed"]:
                    return write_result(failure(
                        "artifact_in_use",
                        "Disposable directory is currently busy or unsafe to remove; retry after processes exit.",
                        read_only=False, stage="remove_artifact", effect="none", **result,
                    ))
                return write_result(success(**result))
            result = list_artifacts(home)
            return write_result(success(**result))
        if args.agent_storage_command == "downloads":
            from lib.developer_cache import developer_caches
            from lib.download_cache import download_caches

            home = pwd.getpwuid(os.geteuid()).pw_dir
            caches = [*download_caches(home), *developer_caches(home)]
            return write_result(from_report(
                {"read_only": True, "caches": caches}, ok=all(c["status"] != "deferred" for c in caches),
                issue="inventory_incomplete", error="Check the deferred cache before relying on its preview",
            ))
        if args.agent_storage_command == "clean-podman":
            from lib.podman_cleanup import clean_podman_images

            result = clean_podman_images(apply=args.apply)
            return _write_cleanup(result, args, "clean_podman")
        if args.agent_storage_command == "clean-go-build":
            from lib.go_cache_cleanup import clean_go_build_cache

            result = clean_go_build_cache(apply=args.apply)
            return _write_cleanup(result, args, "clean_go_build")
        if args.agent_storage_command == "clean-generated":
            from lib.agent.generated_cleanup import clean_generated

            options = {"expected_revision": args.expected_revision} if args.expected_revision else {}
            return clean_generated(args.repository, args.rule, policy_path=args.policy, apply=args.apply,
                                   as_json=args.json, **options)
        if args.agent_storage_command == "project":
            from lib.agent.project_cleanup import inspect_project_cleanup

            result = inspect_project_cleanup(args.repository, policy_path=args.policy,
                                             max_entries=args.max_entries, timeout=args.timeout)
            return write_result(from_report(result, ok=not (result["evidence"] and result["evidence"]["issues"]),
                                            issue="storage_inspection_incomplete", error="Inspect project cleanup evidence issues"))
        result = inspect_storage(paths=args.path, max_entries=args.max_entries, timeout=args.timeout)
        unavailable_selection = any(
            row["category"] == "selected" and row["status"] == "unavailable"
            for row in result["candidates"]
        )
        if getattr(args, "summary", False):
            result = _summarize_inventory(result)
        return write_result(from_report(result, ok=not (result["issues"] or unavailable_selection),
                                        issue="storage_inspection_incomplete", error="Inspect storage issues and candidate status"))
    except (OSError, ValueError) as exc:
        issue = exception_issue(exc)
        applying = (
            bool(getattr(args, "apply", False))
            or args.agent_storage_command in ("register-artifact", "keep-artifact", "remove-artifact")
            or getattr(args, "lifespan_command", None) in ("set", "met", "clear")
        )
        details = {"stage": args.agent_storage_command.replace("-", "_"),
                   "effect": "none" if issue == "invalid_input" else "unknown"} if applying else {}
        return write_result(failure(issue, str(exc), read_only=not applying, **details))


def _write_cleanup(result: dict, args: argparse.Namespace, stage: str) -> int:
    ok = result["status"] in ("preview", "cleaned", "absent")
    if args.apply and not ok:
        result = {**result, "stage": stage, "effect": "unknown"}
    return write_result(from_report(result, ok=ok, issue="cleanup_failed", error="Inspect the cleanup status and recovery details"))
