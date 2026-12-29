"""Read-only reference checks shared by checkout cleanup operations."""

from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import sqlite3
import time

from lib.t3code_state import managed_debian_t3_base, t3_v2_database


def _inside(candidate: str, path: Path) -> bool:
    if not isinstance(candidate, str) or not os.path.isabs(candidate):
        raise ValueError("Invalid checkout reference")
    return Path(candidate).resolve().is_relative_to(path)


def _tasks(home: Path, path: Path) -> tuple[int, int]:
    from lib.agent.tasks import AgentTasks

    store = AgentTasks(str(home))
    try:
        store.path.lstat()
    except FileNotFoundError:
        return 0, 0
    state = store.snapshot()
    running = [run["task"] for run in state["runs"] if run["status"] == "running"]
    active, saved = set(), set()
    for task in [*state["tasks"], *running]:
        locations = [task["directory"], *task["writable_directories"]]
        if task["workspace"] == "worktree":
            workspace = store.contexts.load(task["id"])["workspace"]
            if workspace is not None:
                locations.append(workspace["path"])
        if any(_inside(directory, path) for directory in locations):
            saved.add(task["id"])
            if task in running or task["queued"] or task["enabled"]:
                active.add(task["id"])
    return len(saved), len(active)


def _t3(home: Path, path: Path, primary: Path, branch: str | None) -> int:
    """Inspect only managed local project and thread metadata, including the live WAL."""
    database = t3_v2_database(managed_debian_t3_base(home), uid=os.geteuid())
    if database is None:
        return 0
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1)) as connection:
        connection.execute("PRAGMA query_only = ON")
        connection.execute("PRAGMA trusted_schema = OFF")
        deadline = time.monotonic() + 3
        connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        query = """
            SELECT project_id, workspace_root, NULL FROM projection_projects WHERE deleted_at IS NULL
            UNION ALL
            SELECT project_id, worktree_path, branch FROM projection_threads WHERE deleted_at IS NULL
            UNION ALL
            SELECT project_id, json_extract(payload_json, '$.worktreePath'), json_extract(payload_json, '$.branch')
            FROM orchestration_v2_projection_threads WHERE deleted_at IS NULL
            UNION ALL
            SELECT project_id, worktree_path, branch FROM orchestration_v2_thread_launch_workflows
            WHERE status NOT IN ('completed', 'failed', 'cancelled')
        """
        projects = set()
        for index, (project, root) in enumerate(connection.execute(
                "SELECT project_id, workspace_root FROM projection_projects WHERE deleted_at IS NULL")):
            if index >= 5000 or time.monotonic() >= deadline:
                raise ValueError("T3 project inventory limit")
            if Path(root).resolve() == primary:
                projects.add(project)
        count = 0
        for index, (project, location, selected) in enumerate(connection.execute(query)):
            if index >= 50000 or time.monotonic() >= deadline:
                raise ValueError("T3 reference inventory limit")
            if (location is not None and _inside(location, path)
                    or branch and project in projects and selected in (branch, "refs/heads/" + branch)):
                count += 1
        return count


def checkout_references(home: Path, path: Path, primary: Path, branch: str | None) -> dict:
    """Keep unknown coverage distinct from zero references. Never report prompts."""
    result = {"t3_references": None, "task_references": None, "active_tasks": None, "issues": []}
    try:
        result["task_references"], result["active_tasks"] = _tasks(home, path)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
        result["issues"].append("task_inventory_unavailable")
    try:
        result["t3_references"] = _t3(home, path, primary, branch)
    except (OSError, ValueError, RuntimeError, sqlite3.Error, TypeError):
        result["issues"].append("t3_inventory_unavailable")
    return result
