"""Inspect live coding work without treating persistent agent servers as busy."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import stat

from lib.validation import validate_filesystem_path


_PROVIDERS = frozenset({"codex", "claude", "opencode", "agy"})
_ROLLOUT_LIMIT = 1024 * 1024
_T3_V2_DATABASE = "statev2.sqlite"
_AGY_PRINT_OPTIONS = frozenset({b"p", b"print", b"prompt"})
_AGY_NON_WORK_SWITCHES = frozenset({b"hub", b"remote-control", b"h", b"help", b"version"})
_AGY_VALUE_OPTIONS = frozenset({
    b"add-dir", b"agent", b"conversation", b"effort", b"hub-port", b"i",
    b"input-format", b"json-schema", b"log-file", b"mode", b"model",
    b"output-format", b"print-timeout", b"project", b"prompt-interactive",
    b"r", b"resume", b"settings",
})
_AGY_SWITCHES = frozenset({
    b"c", b"continue", b"dangerously-skip-permissions",
    b"disable-slash-commands", b"new-project", b"remote-agent", b"sandbox",
})
_CODEX_VALUE_OPTIONS = frozenset({
    b"-c", b"--config", b"--enable", b"--disable", b"--remote",
    b"--remote-auth-token-env", b"-i", b"--image", b"-m", b"--model",
    b"--local-provider", b"-p", b"--profile", b"-s", b"--sandbox",
    b"-a", b"--ask-for-approval", b"-C", b"--cd", b"--add-dir",
    b"--env",
})
_CODEX_SWITCHES = frozenset({
    b"--strict-config", b"--oss", b"--approve-for-me", b"--full-auto",
    b"--dangerously-bypass-approvals-and-sandbox", b"--dangerously-bypass-hook-trust",
    b"--worktree", b"--search", b"--no-alt-screen", b"--no-daemon", b"--cloud",
    b"-h", b"--help", b"-V", b"--version",
})


def _agy_one_shot(parts: list[bytes]) -> bool:
    """Recognize non-streaming headless ``agy`` print invocations."""
    arguments = iter(parts)
    print_mode = False
    for argument in arguments:
        if argument == b"--":
            break
        if not argument.startswith(b"-") or argument == b"-":
            break  # Subcommands such as acp and remote-control end top-level flags.
        option, separator, value = argument.partition(b"=")
        flag = option.removeprefix(b"--") if option.startswith(b"--") else option[1:]
        if not flag or flag.startswith(b"-"):
            return False
        if flag in _AGY_NON_WORK_SWITCHES:
            return False
        if flag in _AGY_PRINT_OPTIONS:
            if not separator:
                value = next(arguments, b"")
                if not value:
                    return False
            elif not value:
                return False
            print_mode = True
        elif flag in _AGY_VALUE_OPTIONS:
            if not separator:
                supplied = next(arguments, None)
                if supplied is None:
                    return False
                value = supplied
            if flag == b"input-format" and value != b"text":
                return False  # stream-json keeps stdin open across idle waits.
        elif flag in _AGY_SWITCHES:
            continue
        else:
            return False
    return print_mode


def _one_shot(process: Path, name: str) -> bool:
    """Recognize executing CLI modes, excluding app servers and open prompts.

    A command line that cannot be classified is not treated as work, so an
    unrecognized session never holds back a restart on its own.
    """
    with (process / "cmdline").open("rb") as handle:
        raw = handle.read(4097)
    parts = raw[:4096].rstrip(b"\0").split(b"\0")[1:]
    if len(raw) > 4096:
        parts = parts[:-1]  # The last argument may be cut short.
    arguments = iter(parts)
    if name == "claude":
        return any(argument in {b"-p", b"--print"} for argument in arguments)
    if name == "agy":
        return _agy_one_shot(parts)
    if name != "codex":
        return next(arguments, b"") == b"run"
    for argument in arguments:
        if argument == b"--":
            return False  # A following prompt is not a subcommand.
        option, separator, _ = argument.partition(b"=")
        if option in _CODEX_VALUE_OPTIONS:
            if not separator and next(arguments, None) is None:
                return False
        elif argument[:2] in _CODEX_VALUE_OPTIONS and not argument.startswith(b"--"):
            continue  # Attached short-option value, such as -cmodel=... .
        elif argument in _CODEX_SWITCHES:
            continue
        elif argument.startswith(b"-"):
            return False  # An unknown option may consume the next argument.
        else:
            return argument in {b"exec", b"e", b"review"}
    return False


def _codex_turn_active(descriptor: Path) -> bool:
    """Read lifecycle events only from a rollout held open by a live provider.

    No paths or event contents are returned. An open writer with a long turn
    whose start lies outside the bounded tail remains active until a terminal
    lifecycle event is seen. Closed historical rollouts are never scanned.
    """
    descriptor_fd = os.open(descriptor, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(descriptor_fd, "rb") as handle:
        metadata = os.fstat(handle.fileno())
        if not stat.S_ISREG(metadata.st_mode) or not metadata.st_size:
            return False
        offset = max(0, metadata.st_size - _ROLLOUT_LIMIT)
        handle.seek(offset)
        if offset:
            handle.readline(_ROLLOUT_LIMIT)
        lines = handle.read(_ROLLOUT_LIMIT).splitlines()
    for line in reversed(lines):
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if not isinstance(event, dict) or event.get("type") != "event_msg":
            continue
        payload = event.get("payload")
        if not isinstance(payload, dict):
            continue
        kind = payload.get("type")
        if kind in {"task_started", "turn_started"}:
            return True
        if kind in {"task_complete", "turn_complete", "turn_aborted", "shutdown_complete"}:
            return False
    return bool(offset)


def _process_started_at(process: Path, proc_root: Path) -> str:
    """Bind persisted activity to the current server process, including reboot."""
    boot_time = None
    with (proc_root / "stat").open(encoding="ascii") as handle:
        for line in handle:
            if line.startswith("btime "):
                boot_time = int(line.split()[1])
                break
    if boot_time is None:
        raise ValueError("Process boot time is unavailable")
    # comm may contain spaces and parentheses; fields after its last ')' start
    # at field 3, so starttime (field 22) has index 19 in this suffix.
    fields = (process / "stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()
    started = boot_time + int(fields[19]) / os.sysconf("SC_CLK_TCK")
    return datetime.fromtimestamp(started, timezone.utc).isoformat()


def _t3_workflow_code_active(connection: sqlite3.Connection, started_at: str) -> bool:
    """Read the optional T3 0.1.12+ workflow journal for executing code steps."""
    tables = connection.execute("""
        SELECT name FROM sqlite_schema
        WHERE type = 'table' AND name IN ('workflow_runs', 'workflow_steps')
    """).fetchall()
    if not tables:
        return False
    if len(tables) != 2:
        raise ValueError("Incomplete T3 workflow journal")
    # A sibling can set the run to waiting while this step still executes.
    # T3 also executes onEnd for cancelled runs after marking them terminal.
    executing_step = connection.execute("""
        SELECT 1 FROM workflow_runs AS run
        JOIN workflow_steps AS step ON step.run_id = run.run_id
        WHERE run.status IN ('running', 'waiting', 'cancelled')
          AND (run.ended_at IS NULL OR run.status = 'cancelled')
          AND step.kind = 'step' AND step.status = 'running' AND step.ended_at IS NULL
          AND julianday(step.started_at) >= julianday(?)
        LIMIT 1
    """, (started_at,)).fetchone()
    if executing_step is None:
        return False
    # Turning Workflows off unregisters the runner but leaves interrupted steps
    # in the journal. Runner heartbeats have whole-second precision.
    return connection.execute("""
        SELECT 1 FROM cluster_runners
        WHERE unixepoch(last_heartbeat) >= unixepoch(?)
        LIMIT 1
    """, (started_at,)).fetchone() is not None


def _t3_work_active(database: Path, started_at: str, uid: int, *, v2: bool) -> bool:
    """Query activity metadata, using the live WAL and no database writes."""
    metadata = database.lstat()
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != uid:
        raise ValueError("Unsafe T3 activity database")
    validate_filesystem_path(str(database), must_exist=True)
    connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1)
    try:
        connection.execute("PRAGMA query_only = ON")
        connection.execute("PRAGMA trusted_schema = OFF")
        # Bound reads even if an unexpectedly large or damaged projection is
        # supplied. SQLite busy waits are separately bounded by timeout above.
        remaining = 10000

        def progress() -> int:
            nonlocal remaining
            remaining -= 1
            return int(remaining <= 0)

        connection.set_progress_handler(progress, 1000)
        if v2:
            query = """
                WITH RECURSIVE waiting_nodes(node_id) AS (
                    SELECT node_id FROM orchestration_v2_projection_runtime_requests
                    WHERE status = 'pending'
                    UNION
                    SELECT child.subagent_id FROM orchestration_v2_projection_subagents AS child
                    JOIN orchestration_v2_projection_runtime_requests AS request
                      ON request.thread_id = child.child_thread_id
                    WHERE request.status = 'pending'
                    UNION
                    SELECT node.parent_node_id FROM orchestration_v2_projection_nodes AS node
                    JOIN waiting_nodes AS waiting ON waiting.node_id = node.node_id
                    WHERE node.parent_node_id IS NOT NULL
                )
                SELECT 1 FROM orchestration_v2_projection_runs AS run
                WHERE status IN ('preparing', 'starting', 'running')
                  AND julianday(requested_at) >= julianday(?)
                  AND NOT EXISTS (
                    SELECT 1 FROM orchestration_v2_projection_runtime_requests AS request
                    WHERE request.thread_id = run.thread_id AND request.status = 'pending'
                  )
                UNION ALL
                SELECT 1 FROM orchestration_v2_projection_provider_turns AS turn
                WHERE status = 'running' AND julianday(started_at) >= julianday(?)
                  AND NOT EXISTS (
                    SELECT 1 FROM orchestration_v2_projection_runtime_requests AS request
                    WHERE request.status = 'pending' AND (
                      request.provider_turn_id = turn.provider_turn_id OR
                      (request.provider_turn_id IS NULL AND request.node_id = turn.node_id)
                    )
                  )
                UNION ALL
                SELECT 1 FROM orchestration_v2_projection_subagents AS child
                WHERE origin = 'provider_native' AND status IN ('running', 'waiting')
                  AND completed_at IS NULL AND julianday(started_at) >= julianday(?)
                  AND NOT EXISTS (
                    SELECT 1 FROM waiting_nodes WHERE node_id = child.subagent_id
                  )
                UNION ALL
                SELECT 1 FROM orchestration_v2_projection_turn_items AS item
                WHERE type IN ('command_execution', 'dynamic_tool', 'subagent')
                  AND status IN ('running', 'waiting') AND julianday(updated_at) >= julianday(?)
                  AND NOT (type = 'dynamic_tool' AND
                    COALESCE(json_extract(payload_json, '$.input.persistent'), 0) = 1)
                  AND NOT EXISTS (
                    SELECT 1 FROM orchestration_v2_projection_runs AS run
                    WHERE run.run_id = item.run_id AND run.status = 'rolled_back'
                  )
                  AND NOT EXISTS (
                    SELECT 1 FROM waiting_nodes WHERE node_id = item.node_id
                  )
                UNION ALL
                SELECT 1 FROM orchestration_v2_projection_provider_threads AS thread
                WHERE status IN ('active', 'idle') AND julianday(updated_at) >= julianday(?)
                  AND EXISTS (
                    SELECT 1 FROM json_each(thread.payload_json, '$.pendingBackgroundTasks') AS task
                    WHERE COALESCE(json_extract(task.value, '$.kind'), '') != 'monitor'
                  )
                LIMIT 1
            """
            parameters = (started_at,) * 5
        else:
            query = """
                SELECT 1 FROM projection_thread_sessions
                WHERE status = 'running' AND active_turn_id IS NOT NULL
                  AND julianday(updated_at) >= julianday(?) LIMIT 1
            """
            parameters = (started_at,)
        if connection.execute(query, parameters).fetchone() is not None:
            return True
        return v2 and _t3_workflow_code_active(connection, started_at)
    finally:
        connection.close()


def _t3_databases(open_paths: set[Path]) -> dict[Path, bool]:
    """Identify live databases by path and whether they use the V2 schema."""
    databases = {
        path: path.name == _T3_V2_DATABASE
        for path in open_paths
        if path.parent.name == "userdata" and path.name in {"state.sqlite", _T3_V2_DATABASE}
    }
    # Linux exposes the resolved path of an open file. The server keeps this
    # lock beside its logical database path, even if the database is symlinked.
    for path in open_paths:
        if path.name != "server-owner.sqlite":
            continue
        try:
            database = Path(os.path.realpath(path.with_name(_T3_V2_DATABASE), strict=True))
        except FileNotFoundError:
            continue
        if database in open_paths:
            databases[database] = True
    return databases


def active_agent_workloads(uid: int, *, proc_root: str = "/proc") -> list[str] | None:
    """Return category-only live work, or None when its state cannot be read.

    Long-lived servers, terminals, multiplexer sessions, and working directories
    are not activity signals. Discover T3 state through descriptors of processes
    that actually have its database open, rather than scanning saved history.
    """
    validate_filesystem_path(proc_root, must_exist=True)
    root = Path(proc_root)
    categories: set[str] = set()
    databases: dict[tuple[Path, bool], str] = {}
    database_owners: set[int] = set()
    parents: dict[int, int] = {}
    providers: list[tuple[Path, str, list[Path]]] = []
    try:
        processes = list(root.iterdir())
        for process in processes:
            if not process.name.isdigit():
                continue
            try:
                metadata = process.lstat()
                if metadata.st_uid != uid or not stat.S_ISDIR(metadata.st_mode):
                    continue
                name = (process / "comm").read_text(encoding="utf-8").strip()
                fields = (process / "stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()
                parents[int(process.name)] = int(fields[1])
                rollouts: list[Path] = []
                open_paths: set[Path] = set()
                for descriptor in (process / "fd").iterdir():
                    try:
                        target = descriptor.readlink()
                    except FileNotFoundError:
                        continue
                    if target.is_absolute():
                        open_paths.add(target)
                    if name == "codex" and target.suffix == ".jsonl" and (
                        "sessions" in target.parts and target.name.startswith("rollout-")
                    ):
                        rollouts.append(descriptor)
                process_databases = _t3_databases(open_paths)
                if process_databases:
                    started_at = _process_started_at(process, root)
                    for database in process_databases.items():
                        databases[database] = min(databases.get(database, started_at), started_at)
                    database_owners.add(int(process.name))
                if name in _PROVIDERS:
                    providers.append((process, name, rollouts))
            except (FileNotFoundError, ProcessLookupError):
                continue  # Normal /proc race, not a saved activity lease.
        for (database, v2), started_at in databases.items():
            if _t3_work_active(database, started_at, uid, v2=v2):
                categories.add("T3 agent work")
        for process, name, rollouts in providers:
            ancestor = int(process.name)
            seen = set()
            while ancestor in parents and ancestor not in seen and ancestor not in database_owners:
                seen.add(ancestor)
                ancestor = parents[ancestor]
            if ancestor in database_owners:
                continue  # T3 knows whether this provider is running or waiting.
            try:
                if _one_shot(process, name):
                    categories.add("coding agent task")
                elif any(_codex_turn_active(descriptor) for descriptor in rollouts):
                    categories.add("coding agent turn")
            except (OSError, ValueError):
                continue  # An unreadable session is not evidence of work.
    except (OSError, ValueError, IndexError, OverflowError, sqlite3.Error):
        return None
    return sorted(categories)
