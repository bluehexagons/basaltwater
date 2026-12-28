"""Plan and remove idle, locally owned T3 Codex sessions through Codex."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import UTC, datetime, timedelta
import fcntl
import heapq
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
from uuid import UUID

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib.validation import validate_filesystem_path


DEFAULT_RETENTION_DAYS = 7
ROLLOUT = re.compile(r"rollout-.*-([0-9a-f-]{36})\.jsonl(\.zst)?$")
TERMINAL_RUNS = {"completed", "interrupted", "failed", "cancelled", "rolled_back"}


def owned_file(path: Path) -> os.stat_result:
    validate_filesystem_path(str(path), must_exist=True)
    info = path.lstat()
    if (path.resolve() != path or not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid() or info.st_nlink != 1):
        raise ValueError("Unexpected file owner, type or links")
    return info


def private_json(path: Path) -> dict:
    if owned_file(path).st_mode & 0o077:
        raise ValueError("Review and plan files must be owner-only")
    return json.loads(path.read_text())


def connection(path: Path) -> sqlite3.Connection:
    owned_file(path)
    db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    return db


def native_state(home: Path) -> Path:
    databases = [(int(match[1]), path) for path in home.glob("state_*.sqlite")
                 if (match := re.fullmatch(r"state_(\d+)\.sqlite", path.name))]
    if not databases:
        raise ValueError("No local Codex state database")
    return max(databases)[1]


def rollout_header(path: Path, compressed: bool) -> dict:
    owned_file(path)
    if compressed:
        # Read only the first record, including from compressed archives.
        with subprocess.Popen(
            ["zstd", "--quiet", "--decompress", "--stdout", "--", str(path)],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        ) as proc:
            assert proc.stdout is not None
            try:
                line = proc.stdout.readline(1024 * 1024)
            finally:
                proc.terminate()
    else:
        with path.open("rb") as stream:
            line = stream.readline(1024 * 1024)
    record = json.loads(line)
    if not line.endswith(b"\n") or record["type"] != "session_meta":
        raise ValueError("Unrecognized Codex rollout header")
    return record["payload"]


def rollouts(home: Path) -> tuple[dict[str, list[Path]], set[tuple[str, str]]]:
    paths: dict[str, list[Path]] = defaultdict(list)
    history = set()

    def fail(error: OSError) -> None:
        raise error

    for directory in ("sessions", "archived_sessions"):
        root = home / directory
        if not root.exists():
            continue
        if root.resolve() != root:
            raise ValueError("Unexpected Codex rollout root")
        for folder, dirs, files in os.walk(root, onerror=fail):
            if any((Path(folder) / entry).is_symlink() for entry in dirs):
                raise ValueError("Symlink in Codex rollout tree")
            for filename in files:
                if not (match := ROLLOUT.fullmatch(filename)):
                    continue
                path = Path(folder) / filename
                rollout_id = str(UUID(match[1]))
                meta = rollout_header(path, bool(match[2]))
                # A revert can replace a rollout with a different rollout ID for the same thread.
                thread_id = str(UUID(meta["id"]))
                paths[thread_id].append(path)
                paths[rollout_id]  # Keep the alias visible for reference resolution.
                if base := meta.get("history_base"):
                    history.add((str(UUID(base["thread_id"])), thread_id))
                if attached := meta.get("attached_thread_parent_id"):
                    history.add((str(UUID(attached)), thread_id))
                if rollout_id != thread_id:
                    history.add((rollout_id, thread_id))
    return paths, history


def components(edges: set[tuple[str, str]], ids: set[str]) -> list[list[str]]:
    """Return connected dependency groups with each dependent before its source."""
    neighbors: dict[str, set[str]] = defaultdict(set)
    parents: dict[str, set[str]] = defaultdict(set)
    children: dict[str, set[str]] = defaultdict(set)
    for parent, child in edges:
        if parent == child:
            continue
        neighbors[parent].add(child)
        neighbors[child].add(parent)
        parents[child].add(parent)
        children[parent].add(child)

    groups = []
    while ids:
        start = min(ids)
        group = {start}
        pending = [start]
        while pending:
            for node in neighbors[pending.pop()] - group:
                group.add(node)
                pending.append(node)
        ids.difference_update(group)

        remaining = {node: len(children[node]) for node in group}
        leaves = [node for node, count in remaining.items() if count == 0]
        heapq.heapify(leaves)
        ordered = []
        while leaves:
            node = heapq.heappop(leaves)
            ordered.append(node)
            for parent in parents[node]:
                remaining[parent] -= 1
                if remaining[parent] == 0:
                    heapq.heappush(leaves, parent)
        if len(ordered) != len(group):
            # Cyclic ancestry deserves a review even when every member is idle.
            ordered = []
        groups.append(ordered)
    return groups


def t3_edges(db: sqlite3.Connection, extant: set[str]) -> set[tuple[str, str]]:
    rows = db.execute("""
        SELECT p.thread_id AS owner, p.provider_thread_id AS binding,
               json_extract(p.payload_json, '$.nativeThreadRef.nativeId') AS native,
               json_extract(p.payload_json, '$.forkedFrom.providerThreadId') AS parent
        FROM orchestration_v2_projection_provider_threads p WHERE driver='codex'
    """).fetchall()
    bindings = {row["binding"]: row["native"] for row in rows}
    return {
        (bindings[row["parent"]], row["native"])
        for row in rows if row["parent"] in bindings
        and bindings[row["parent"]] in extant and row["native"] in extant
    }


def native_edges(db: sqlite3.Connection) -> set[tuple[str, str]]:
    return set(map(tuple, db.execute("""
        SELECT parent_thread_id, child_thread_id FROM thread_spawn_edges
        UNION SELECT attached_thread_parent_id, id FROM threads
        WHERE attached_thread_parent_id IS NOT NULL
    """)))


def old_enough(value: str | None, cutoff: datetime) -> bool:
    return value is None or datetime.fromisoformat(value) <= cutoff


def observe(db: sqlite3.Connection, t3: sqlite3.Connection, home: Path,
            sid: str, paths: list[Path], cutoff: datetime) -> dict:
    row = db.execute("""
        SELECT rollout_path, updated_at, is_pinned, thread_section_id
        FROM threads WHERE id=?
    """, (sid,)).fetchone()
    if not row or len(paths) != 1 or paths[0] != Path(row["rollout_path"]):
        raise ValueError("ambiguous or unindexed native rollout")
    path = paths[0]
    if not path.is_relative_to(home / "sessions") and not path.is_relative_to(home / "archived_sessions"):
        raise ValueError("native rollout outside owner directories")
    info = owned_file(path)
    if max(info.st_mtime, row["updated_at"]) > cutoff.timestamp():
        raise ValueError("recent native activity")
    if row["is_pinned"] or row["thread_section_id"]:
        raise ValueError("pinned or sectioned native session")

    bindings = t3.execute("""
        SELECT thread_id, provider_thread_id, provider_instance_id
        FROM orchestration_v2_projection_provider_threads WHERE driver='codex'
        AND (CASE WHEN json_valid(payload_json)
              THEN json_extract(payload_json, '$.nativeThreadRef.nativeId') END)=?
    """, (sid,)).fetchall()
    if len(bindings) != 1 or bindings[0]["provider_instance_id"] != "codex":
        raise ValueError("unverified T3 ownership")
    owner, binding, _ = bindings[0]
    saved = t3.execute("""
        SELECT t.active_provider_thread_id, c.item_count,
               json_extract(t.payload_json, '$.settledAt') AS settled,
               json_extract(t.payload_json, '$.pinnedAt') AS pinned,
               json_extract(t.payload_json, '$.worktreePath') AS worktree,
               json_extract(t.payload_json, '$.guestShare') AS shared,
               EXISTS(SELECT 1 FROM json_each(t.payload_json, '$.pullRequests') pr
                      WHERE coalesce(json_extract(pr.value, '$.state'), 'unknown') NOT IN ('merged','closed')
                         OR json_extract(pr.value, '$.watching')=1) AS open_pr,
               (json_type(t.payload_json, '$.linkedPullRequest')='object'
                    AND NOT EXISTS(SELECT 1 FROM json_each(t.payload_json, '$.pullRequests') pr
                        WHERE json_extract(pr.value, '$.url')=json_extract(t.payload_json, '$.linkedPullRequest.url')
                        AND json_extract(pr.value, '$.state') IN ('merged','closed'))) AS unresolved_linked_pr
        FROM orchestration_v2_projection_threads t
        JOIN orchestration_v2_projection_thread_item_counts c USING(thread_id)
        WHERE t.thread_id=? AND t.deleted_at IS NULL
    """, (owner,)).fetchone()
    if (not saved or not saved["item_count"] or not saved["settled"]
            or saved["pinned"] or saved["worktree"] or saved["shared"] or saved["open_pr"]
            or saved["unresolved_linked_pr"]):
        raise ValueError("T3 history or owner retention check")
    if t3.execute("""
        SELECT 1 FROM scheduled_tasks WHERE thread_id=? OR pending_outcome_thread_id=?
        UNION ALL SELECT 1 FROM orchestration_v2_projection_runtime_requests
            WHERE thread_id=? AND resolved_at IS NULL
        UNION ALL SELECT 1 FROM orchestration_v2_projection_provider_threads
            WHERE thread_id=? AND (status NOT IN ('idle','closed','archived','superseded','interrupted','failed','completed')
                OR json_array_length(payload_json, '$.pendingBackgroundTasks')>0)
    """, (owner, owner, owner, owner)).fetchone():
        raise ValueError("pending T3 work or schedule")
    for run in t3.execute("""
        SELECT status, completed_at FROM orchestration_v2_projection_runs WHERE thread_id=?
    """, (owner,)):
        if (run["status"] not in TERMINAL_RUNS or not run["completed_at"]
                or not old_enough(run["completed_at"], cutoff)):
            raise ValueError("recent or unfinished T3 run")
    last_message = t3.execute("""
        SELECT max(updated_at) FROM orchestration_v2_projection_turn_items
        WHERE thread_id=? AND type IN ('user_message','assistant_message')
    """, (owner,)).fetchone()[0]
    if not last_message or not old_enough(last_message, cutoff):
        raise ValueError("recent or unverified T3 messages")
    if t3.execute("""
        SELECT 1 FROM orchestration_v2_projection_context_transfers x
        WHERE x.source_thread_id=? AND x.status NOT IN ('consumed','cancelled')
           AND (EXISTS (SELECT 1 FROM orchestration_v2_projection_threads d
                 WHERE d.thread_id=x.target_thread_id AND d.deleted_at IS NULL)
             OR EXISTS (SELECT 1 FROM orchestration_v2_projection_runs r
                 WHERE r.run_id=x.target_run_id OR r.thread_id=x.target_thread_id)
             OR x.target_thread_id IS NULL OR x.updated_at>?)
    """, (owner, cutoff.isoformat(timespec="milliseconds").replace("+00:00", "Z"))).fetchone():
        raise ValueError("unfinished T3 context transfer with destination or recent activity")
    return {
        "id": sid, "owner": owner, "binding": binding, "current": saved[0] == binding,
        "item_count": saved["item_count"], "path": str(path), "bytes": info.st_blocks * 512,
        "identity": [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size],
    }


def busy(members: list[dict]) -> bool:
    tokens = {os.fsencode(m["id"]) for m in members}
    for proc in Path("/proc").iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            if proc.stat().st_uid != os.getuid():
                continue
            args = (proc / "cmdline").read_bytes()
            if any(token in args for token in tokens):
                return True
            provider = any(name in args.lower() for name in (b"codex", b"t3code", b"t3-code"))
            try:
                env = (proc / "environ").read_bytes()
                if any(token in env for token in tokens):
                    return True
                for fd in (proc / "fd").iterdir():
                    try:
                        if any(token in os.fsencode(os.readlink(fd)) for token in tokens):
                            return True
                    except FileNotFoundError:
                        continue
            except PermissionError:
                if provider:
                    return True
        except (FileNotFoundError, ProcessLookupError):
            continue
    return False


def snapshot(db: sqlite3.Connection, t3: sqlite3.Connection,
             home: Path) -> tuple[dict[str, list[Path]], list[list[str]]]:
    paths, edges = rollouts(home)
    indexed = {r[0] for r in db.execute("SELECT id FROM threads")}
    edges.update(native_edges(db))
    edges.update(t3_edges(t3, indexed | paths.keys()))
    return paths, components(edges, set(paths) | indexed)


def append_receipt(fd: int, event: dict) -> None:
    event["at"] = datetime.now(UTC).isoformat()
    with os.fdopen(os.dup(fd), "a") as journal:
        journal.write(json.dumps(event) + "\n")
        journal.flush()
        os.fsync(journal.fileno())


def native_present(db: sqlite3.Connection, sid: str) -> bool:
    return db.execute("SELECT 1 FROM threads WHERE id=?", (sid,)).fetchone() is not None


def saved_thread(t3: sqlite3.Connection, owner: str, item_count: int) -> bool:
    return t3.execute("""SELECT 1 FROM orchestration_v2_projection_thread_item_counts c
        JOIN orchestration_v2_projection_threads t USING(thread_id)
        WHERE c.thread_id=? AND c.item_count>=? AND t.deleted_at IS NULL""", (owner, item_count)).fetchone() is not None


def reconcile(fd: int, db: sqlite3.Connection, t3: sqlite3.Connection,
              paths: dict[str, list[Path]]) -> tuple[set[str], int]:
    """Classify interrupted calls from their current file and owner state."""
    attempts = {}
    malformed = 0
    with os.fdopen(os.dup(fd)) as journal:
        journal.seek(0)
        for line in journal:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                malformed += 1
                if not line.endswith("\n"):
                    os.write(fd, b"\n")
                    os.fsync(fd)
                    break
                continue
            if "id" not in event:
                continue
            if event["result"] == "attempt":
                attempts[event["id"]] = event
            elif event["result"] in ("deleted", "retryable"):
                attempts.pop(event["id"], None)
    unresolved = set()
    for sid, event in attempts.items():
        disk = bool(paths.get(sid)) or os.path.lexists(event["path"])
        indexed = native_present(db, sid)
        if not disk and not indexed and saved_thread(t3, event["owner"], event.get("item_count", 1)):
            append_receipt(fd, {**event, "result": "deleted", "reconciled": True})
        elif disk and indexed:
            append_receipt(fd, {**event, "result": "retryable"})
        else:
            unresolved.add(sid)
    return unresolved, malformed


def apply(db: sqlite3.Connection, t3: sqlite3.Connection, home: Path,
          cutoff: datetime, plan: dict, state: Path) -> dict:
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    if state.resolve() != state or state.stat().st_uid != os.getuid() or state.stat().st_mode & 0o077:
        raise ValueError("Expected an owner-only receipt directory")
    fd = os.open(state / "session-cleanup.jsonl", os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    results: Counter = Counter(deleted=0, allocated_bytes=0, deferred=0)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        info = os.fstat(fd)
        if info.st_mode & 0o077 or info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Expected an owner-only receipt file")
        paths, groups = snapshot(db, t3, home)
        unresolved, malformed = reconcile(fd, db, t3, paths)
        results["unresolved_prior_calls"] = len(unresolved)
        results["malformed_receipt_lines"] = malformed
        grouped = {tuple(group) for group in groups}
        known_ids = set(paths) | {r[0] for r in db.execute("SELECT id FROM threads")}
        initial_lineage = t3_edges(t3, known_ids)
        for members in plan["groups"]:
            ids = tuple(member["id"] for member in members)
            group_ids = set(ids)
            try:
                extant = set(paths) | {r[0] for r in db.execute("SELECT id FROM threads")}
                changed = initial_lineage ^ t3_edges(t3, extant)
                if (ids not in grouped or group_ids & unresolved
                        or any(group_ids.intersection(edge) for edge in changed)
                        or [observe(db, t3, home, sid, paths[sid], cutoff) for sid in ids] != members
                        or busy(members)):
                    raise ValueError("group changed or in use")
            except (KeyError, ValueError, OSError) as exc:
                results["deferred"] += len(ids)
                append_receipt(fd, {"group": ids, "result": "deferred", "reason": str(exc)})
                continue

            for index, member in enumerate(members):
                sid = member["id"]
                try:
                    if (observe(db, t3, home, sid, paths[sid], cutoff) != member or busy([member])
                            or any(parent == sid for parent, _ in native_edges(db))):
                        raise ValueError("member changed, is in use or still has native children")
                    append_receipt(fd, {"id": sid, "owner": member["owner"], "result": "attempt",
                                        "path": member["path"], "bytes": member["bytes"],
                                        "item_count": member["item_count"]})
                    command = subprocess.run(
                        ["ionice", "-c", "3", "nice", "-n", "10", "codex", "-c",
                         "analytics.enabled=false", "delete", "--force", sid],
                        env={**os.environ, "CODEX_HOME": str(home)}, stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180,
                    )
                    if (command.returncode or os.path.lexists(member["path"]) or native_present(db, sid)
                            or not saved_thread(t3, member["owner"], member["item_count"])):
                        raise ValueError("native delete or post-delete verification failed")
                except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
                    results["deferred"] += len(members) - index
                    append_receipt(fd, {"id": sid, "result": "deferred", "reason": str(exc)})
                    break
                results["deleted"] += 1
                results["allocated_bytes"] += member["bytes"]
                append_receipt(fd, {"id": sid, "owner": member["owner"], "result": "deleted",
                                    "bytes": member["bytes"]})
    finally:
        os.close(fd)
    return dict(results)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--plan", type=Path, help="write a new private preview plan")
    action.add_argument("--apply", type=Path, help="revalidate and apply a private preview plan")
    parser.add_argument("--review", type=Path, help="restrict preview to the exact IDs of a reviewed group file")
    parser.add_argument("--retention-days", type=int,
                        help=f"full days of inactivity required for a new plan (default: {DEFAULT_RETENTION_DAYS})")
    args = parser.parse_args()
    if args.review and not args.plan:
        parser.error("--review is only used when making a plan")
    if args.retention_days is not None and not args.plan:
        parser.error("--retention-days is only used when making a plan")
    plan = private_json(args.apply) if args.apply else None
    if args.apply and (not isinstance(plan, dict) or not isinstance(plan.get("groups"), list)):
        parser.error("expected a private session cleanup plan with groups")
    retention_days = DEFAULT_RETENTION_DAYS
    if plan is not None:
        retention_days = plan.get("retention_days", DEFAULT_RETENTION_DAYS)
    elif args.retention_days is not None:
        retention_days = args.retention_days
    if type(retention_days) is not int or retention_days < DEFAULT_RETENTION_DAYS:
        parser.error(f"retention days must be an integer of at least {DEFAULT_RETENTION_DAYS}")
    try:
        cutoff = datetime.now(UTC) - timedelta(days=retention_days)
    except OverflowError:
        parser.error("retention days exceed the supported date range")

    home = Path.home() / ".codex"
    t3_root = Path.home() / ".t3/userdata"
    help_text = subprocess.check_output(["codex", "delete", "--help"], text=True, timeout=15)
    if not re.search(r"--force\s+[^\n]*UUID", help_text):
        parser.exit(1, "Codex does not advertise forced deletion by UUID.\n")
    before = shutil.disk_usage(home).free
    with closing(connection(native_state(home))) as db, closing(connection(t3_root / "statev2.sqlite")) as t3:
        if plan is not None:
            result = apply(db, t3, home, cutoff, plan,
                           Path.home() / ".local/state/basaltwater/codex-retention")
            result["free_delta_bytes"] = shutil.disk_usage(home).free - before
            result["retention_days"] = retention_days
            print(json.dumps(result))
            return
        allowed = None
        if args.review:
            allowed = {sid for group in private_json(args.review)["sources"]
                       for sid in [group["source_session"], *(fork["native_id"] for fork in group["forks"])]}
        paths, groups = snapshot(db, t3, home)
        selected = []
        deferred: Counter = Counter()
        for group in groups:
            if not group:
                deferred["dependency cycle"] += 1
                continue
            if allowed is not None and not set(group) & allowed:
                continue
            if allowed is not None and not set(group) <= allowed:
                deferred["dependency outside reviewed batch"] += len(set(group) & allowed)
                continue
            try:
                selected.append([observe(db, t3, home, sid, paths.get(sid, []), cutoff) for sid in group])
            except (ValueError, OSError) as exc:
                deferred[str(exc)] += len(group)
        selected.sort(key=lambda group: -sum(member["bytes"] for member in group))
        fd = os.open(args.plan, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump({"retention_days": retention_days, "groups": selected}, stream, indent=2)
        print(json.dumps({"retention_days": retention_days, "eligible": sum(map(len, selected)), "groups": len(selected),
                          "bytes": sum(member["bytes"] for group in selected for member in group),
                          "deferrals": deferred}))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        sys.exit(f"Codex session cleanup deferred: {exc}")
