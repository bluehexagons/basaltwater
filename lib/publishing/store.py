"""Private durable publishing records, approvals and dispatch identities."""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
import uuid

from lib.validation import validate_filesystem_path, validate_no_control_characters


_SCHEDULER_INDEXES = (
    """CREATE INDEX IF NOT EXISTS idx_records_state
       ON records(kind, json_extract(document, '$.state'))""",
    """CREATE INDEX IF NOT EXISTS idx_records_itch_check
       ON records(kind, json_extract(document, '$.itch_check.state'), json_extract(document, '$.itch_check.next_at'))
       WHERE kind='runs' AND json_extract(document, '$.itch_check.state') IS NOT NULL""",
    """CREATE INDEX IF NOT EXISTS idx_records_art_itch_preview
       ON records(kind, json_extract(document, '$.itch_preview.state'))
       WHERE kind='artifacts' AND json_extract(document, '$.itch_preview.state') IS NOT NULL""",
    """CREATE INDEX IF NOT EXISTS idx_records_art_steam_preview
       ON records(kind, json_extract(document, '$.steam_preview.state'))
       WHERE kind='artifacts' AND json_extract(document, '$.steam_preview.state') IS NOT NULL""",
    """CREATE INDEX IF NOT EXISTS idx_records_archive_retry
       ON records(kind, json_extract(document, '$.retry_at'))
       WHERE kind='archive_cleanup' AND json_extract(document, '$.retry_at') IS NOT NULL""",
    """CREATE INDEX IF NOT EXISTS idx_records_workspace_upload
       ON records(kind, json_extract(document, '$.upload_after'))
       WHERE kind='publishing_workspaces' AND json_extract(document, '$.upload_after') IS NOT NULL""",
    """CREATE INDEX IF NOT EXISTS idx_records_rollout_switches
       ON records(kind) WHERE kind='rollouts' AND json_extract(document, '$.switches') IS NOT NULL""",
    """CREATE INDEX IF NOT EXISTS idx_records_draft_publish
       ON records(kind, json_extract(document, '$.state'), json_extract(document, '$.publish_at')) WHERE kind='drafts'""",
    """CREATE INDEX IF NOT EXISTS idx_records_job_next
       ON records(kind, json_extract(document, '$.state'), json_extract(document, '$.next_at')) WHERE kind='jobs'""",
    """CREATE INDEX IF NOT EXISTS idx_records_watch_next
       ON records(kind, json_extract(document, '$.next_at'))
       WHERE kind='publishing_watches' AND json_extract(document, '$.next_at') IS NOT NULL""",
    """CREATE INDEX IF NOT EXISTS idx_records_runner_next
       ON records(kind, json_extract(document, '$.next_at'))
       WHERE kind='runner_pools' AND json_extract(document, '$.next_at') IS NOT NULL""",
)


def identifier(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}", value):
        raise ValueError("Use an identifier of 1–80 letters, numbers, underscores or hyphens")
    return value


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def private_directory(path: Path) -> Path:
    """Reject linked ancestors and insecure owned state, never silently chmod it."""
    validate_filesystem_path(str(path), must_exist=False)
    path = path.absolute()
    path_str = os.fspath(path)
    ancestors: list[str] = []
    current = path_str
    while True:
        parent = os.path.dirname(current)
        if not parent or parent == current:
            break
        ancestors.append(parent)
        current = parent
    for ancestor in reversed(ancestors):
        if os.path.islink(ancestor):
            raise ValueError("Publishing paths cannot have symbolic links")
    if os.path.islink(path_str):
        raise ValueError("Publishing paths cannot have symbolic links")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Publishing state must be owned by this account with mode 0700")
    return path


def private_file(path: Path) -> None:
    if not path.exists() and not path.is_symlink():
        return
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Publishing files must be private owned regular files without links")


class PublishingBusy(RuntimeError):
    """Another publishing operation holds the requested lease."""


@contextmanager
def file_lock(path: Path, *, blocking: bool = False):
    private_file(path)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError as exc:
            raise PublishingBusy("Publishing account is busy") from exc
        yield fd
    finally:
        os.close(fd)


class PublishingStore:
    """Short serialized transactions, including human approval at dispatch."""

    def __init__(self, home: str | None = None):
        self.home = Path(home or Path.home()).absolute()
        validate_filesystem_path(str(self.home), must_exist=False)
        self.root = self.home / ".local/share/basaltwater/publishing"
        self._schema_identity: tuple[int, int] | None = None

    @contextmanager
    def transaction(self, *, readonly: bool = False):
        private_directory(self.root)
        with file_lock(self.root / "state.lock", blocking=True):
            path = self.root / "state.sqlite3"
            private_file(path)
            # Pre-create securely: sqlite's default file mode follows umask.
            fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            try:
                info = os.fstat(fd)
            finally:
                os.close(fd)
            identity = (info.st_dev, info.st_ino) if info.st_size > 0 else None
            try:
                connection = sqlite3.connect(path, timeout=10)
                try:
                    needs_schema = identity is None or identity != self._schema_identity
                    if needs_schema or not readonly:
                        connection.execute("PRAGMA synchronous=FULL")
                    if needs_schema:
                        connection.execute("CREATE TABLE IF NOT EXISTS records (kind TEXT, id TEXT, document TEXT, PRIMARY KEY(kind,id))")
                        connection.execute("CREATE TABLE IF NOT EXISTS dispatches (identity TEXT PRIMARY KEY, run TEXT NOT NULL)")
                        connection.execute("CREATE TABLE IF NOT EXISTS reviews (revision TEXT PRIMARY KEY, hash TEXT, principal TEXT, reviewed REAL)")
                        for statement in _SCHEDULER_INDEXES:
                            connection.execute(statement)
                        connection.commit()
                        self._schema_identity = (info.st_dev, info.st_ino)
                    if readonly:
                        connection.execute("PRAGMA query_only=ON")
                    connection.execute("BEGIN" if readonly else "BEGIN IMMEDIATE")
                    yield connection
                    connection.commit()
                except BaseException:
                    connection.rollback()
                    raise
                finally:
                    connection.close()
            except sqlite3.Error:
                self._schema_identity = None
                # Disk exhaustion, corruption and SQL errors use the same
                # bounded recovery surface as other private-state failures.
                raise RuntimeError("Publishing database is unavailable; inspect private state and backups") from None

    @staticmethod
    def get(connection, kind: str, record_id: str) -> dict:
        row = connection.execute("SELECT document FROM records WHERE kind=? AND id=?", (kind, identifier(record_id))).fetchone()
        if not row:
            raise ValueError("Publishing record not found")
        return json.loads(row[0])

    @staticmethod
    def put(connection, kind: str, value: dict) -> dict:
        identifier(value["id"])
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
        limit = 32 * 1024 * 1024 if kind == "artifacts" else 256 * 1024
        if len(encoded.encode()) > limit:
            raise ValueError("Publishing record exceeds size limit")
        connection.execute("INSERT OR REPLACE INTO records VALUES(?,?,?)", (kind, value["id"], encoded))
        return value

    @staticmethod
    def records(connection, kind: str, *, limit: int = -1) -> list[dict]:
        rows = connection.execute("SELECT document FROM records WHERE kind=? ORDER BY rowid DESC LIMIT ?", (kind, limit))
        return [json.loads(row[0]) for row in rows]

    def snapshot(self, *, include_uploads: bool = False, run_id: str = "", artifact_id: str = "",
                 preparation_id: str = "", all_destinations: bool = False, writing: bool = False, draft_id: str = "") -> dict:
        from lib.publishing.release_storage import archive_default

        with self.transaction(readonly=True) as db:
            result = {"github_archive_default": archive_default(db)}
            if preparation_id:
                row = db.execute("SELECT json_extract(document, '$.artifact') FROM records WHERE kind='preparations' AND id=?",
                                 (identifier(preparation_id),)).fetchone()
                artifact_id = row[0] if row and row[0] else ""
            actionable = {
                "preparations": ("queued", "running"),
                "jobs": ("enabled", "paused"),
                "runs": ("queued", "running", "unknown", "uploaded-unverified"),
                "drafts": ("needs-review", "changes-requested", "approved", "awaiting-editor"),
                "releases": ("prepared-beta", "promotion-queued", "awaiting-steamworks", "unknown"),
            }
            for kind in ("projects", "artifacts", "runs", "jobs", "drafts", "releases", "accounts", "preparations"):
                # The management list needs every saved destination, even ones
                # without recent activity. Keep polling and history bounded.
                if kind == "projects" and all_destinations:
                    result[kind] = self.records(db, kind)
                    continue
                records = []
                states = actionable.get(kind, ())
                priority = ""
                if states:
                    state = "json_extract(document,'$.state') IN (" + ",".join("?" for _ in states) + ")"
                    if kind == "runs":
                        state += " OR json_extract(document,'$.itch_check.state') IN ('queued', 'running')"
                    priority = "CASE WHEN " + state + " THEN 0 ELSE 1 END,"
                document = ("json_set(json_remove(document, '$.entries', '$.bundled_text'), '$.file_count', json_array_length(document, '$.entries'))"
                            if kind == "artifacts" else "document")
                selected = {"runs": run_id, "artifacts": artifact_id, "preparations": preparation_id, "drafts": draft_id}.get(kind, "")
                rows = db.execute(f"SELECT {document} FROM records WHERE kind=? ORDER BY " + priority + " rowid DESC LIMIT 200",
                                  (kind, *states)).fetchall()
                web_entry = None
                if selected:
                    if kind == "artifacts":
                        focused = db.execute(f"""SELECT {document}, EXISTS (
                            SELECT 1 FROM json_each(document, '$.entries') WHERE json_extract(value, '$.path')='index.html')
                            FROM records WHERE kind=? AND id=?""", (kind, identifier(selected))).fetchone()
                        row = focused[:1] if focused else None
                        web_entry = focused[1] if focused else None
                    else:
                        row = db.execute(f"SELECT {document} FROM records WHERE kind=? AND id=?", (kind, identifier(selected))).fetchone()
                    if row and row not in rows:
                        rows.append(row)
                for row in rows:
                    value = json.loads(row[0])
                    if kind == "artifacts":
                        if value["id"] == selected and web_entry is not None:
                            value["web_entry"] = bool(web_entry)
                    records.append(value)
                result[kind] = records
            # A bounded history must still include the exact source text and
            # project needed to interpret each selected revision or operation.
            sources = {draft["source"] for draft in result["drafts"] if draft["source"]} - {draft["id"] for draft in result["drafts"]}
            result["drafts"].extend(self.get(db, "drafts", source) for source in sorted(sources))
            if writing:
                # Keep review bodies bounded. Fetch only status and links for
                # sibling translations outside the recent history.
                visible = {item["id"] for item in result["drafts"][:40]} | {draft_id}
                families = {d["source"] or d["id"] for d in result["drafts"] if d["id"] in visible}
                result["previous_sources"] = {
                    d["id"]: self.get(db, "drafts", d["replaces"]) for d in result["drafts"]
                    if d["id"] in families and d.get("replaces")}
                result["translation_states"] = list(db.execute("""
                    SELECT json_extract(document,'$.source'), id, json_extract(document,'$.language'),
                           json_extract(document,'$.state') FROM records WHERE kind='drafts'
                    AND json_extract(document,'$.source') IN (SELECT value FROM json_each(?))
                    ORDER BY json_extract(document,'$.created') DESC, id""", (json.dumps(sorted(families)),)))
            projects = {record["project"] for kind in ("artifacts", "runs", "jobs", "drafts", "releases", "preparations") for record in result[kind]}
            projects.update(row[0] for row in db.execute("""
                SELECT DISTINCT destination.value FROM records, json_each(document, '$.destinations') AS destination
                WHERE kind='publishing_tracks'
                """))
            projects -= {project["id"] for project in result["projects"]}
            result["projects"].extend(self.get(db, "projects", project) for project in sorted(projects))
            if include_uploads:
                result["artifact_uploads"] = self.upload_reservations(
                    db, result["artifacts"], {project["id"]: project for project in result["projects"]},
                )
            reviews = {}
            draft_ids = [draft["id"] for draft in result["drafts"]]
            if draft_ids:
                placeholders = ",".join("?" for _ in draft_ids)
                review_rows = {
                    revision: (digest_value, principal, reviewed)
                    for revision, digest_value, principal, reviewed in db.execute(
                        f"SELECT revision,hash,principal,reviewed FROM reviews WHERE revision IN ({placeholders})",
                        draft_ids,
                    )
                }
                for draft in result["drafts"]:
                    row = review_rows.get(draft["id"])
                    if row and row[0] == draft["hash"]:
                        reviews[draft["id"]] = {"hash": row[0], "principal": row[1], "at": row[2]}
            missing_artifacts = sorted({
                run["artifact"] for run in result["runs"]
                if not run.get("build_id") and run.get("artifact")
            })
            if missing_artifacts:
                placeholders = ",".join("?" for _ in missing_artifacts)
                artifact_info = {
                    item_id: (build_id, artifact_digest)
                    for item_id, build_id, artifact_digest in db.execute(
                        "SELECT id, json_extract(document,'$.build_id'), json_extract(document,'$.digest') "
                        f"FROM records WHERE kind='artifacts' AND id IN ({placeholders})",
                        missing_artifacts,
                    )
                }
                for run in result["runs"]:
                    if not run.get("build_id") and run.get("artifact"):
                        row = artifact_info.get(run["artifact"])
                        if row is not None:
                            run["build_id"], run["artifact_digest"] = row
            recent_runs = {run["id"] for run in result["runs"]}
            missing_runs = sorted({
                release["run"] for release in result["releases"]
                if release["run"] not in recent_runs
            })
            if missing_runs:
                placeholders = ",".join("?" for _ in missing_runs)
                run_info = {
                    item_id: (source_json, config_json)
                    for item_id, source_json, config_json in db.execute(
                        "SELECT id, json_extract(document, '$.source'), json_extract(document, '$.project_config') "
                        f"FROM records WHERE kind='runs' AND id IN ({placeholders})",
                        missing_runs,
                    )
                }
                for release in result["releases"]:
                    if release["run"] not in recent_runs:
                        row = run_info.get(release["run"])
                        if row and row[0] and row[1]:
                            release["upload"] = {"source": json.loads(row[0]), "project_config": json.loads(row[1])}
        for draft in result["drafts"]:
            draft["review"] = reviews.get(draft["id"])
        return result

    @staticmethod
    def upload_reservations(db, artifacts: list[dict], projects: dict[str, dict], *,
                            include_scheduled: bool = False) -> dict[str, dict]:
        """Read the reservations an approval would encounter, even outside recent history."""
        from lib.publishing.workflow import upload_identity

        keys = {}
        for artifact in artifacts:
            project = projects[artifact["project"]]
            version = artifact["build_id"]
            keys[artifact["id"]] = (upload_identity(project, artifact["digest"], version=version),
                                    upload_identity(project, artifact["digest"]), version)
        if not keys:
            return {}
        unique = {key for current, legacy, _ in keys.values() for key in (current, legacy)}
        placeholders = ",".join("?" for _ in unique)
        rows = db.execute(f"""
            SELECT dispatches.identity, run.id, json_extract(run.document, '$.state'),
                   coalesce(nullif(json_extract(run.document, '$.build_id'), ''), json_extract(artifact.document, '$.build_id'))
            FROM dispatches JOIN records AS run ON run.kind='runs' AND run.id=dispatches.run
            LEFT JOIN records AS artifact ON artifact.kind='artifacts'
                AND nullif(json_extract(run.document, '$.build_id'), '') IS NULL
                AND artifact.id=json_extract(run.document, '$.artifact')
            WHERE dispatches.identity IN ({placeholders})
              AND (? OR json_extract(run.document, '$.state') != 'queued' OR coalesce(json_extract(run.document, '$.job'), '') = '')
            """, (*unique, include_scheduled))
        runs = {identity: {"id": run, "state": state, "build_id": build_id} for identity, run, state, build_id in rows}
        reservations = {}
        for artifact, (current, legacy, version) in keys.items():
            if current in runs:
                reservations[artifact] = runs[current]
            elif legacy in runs and runs[legacy]["build_id"] == version:
                # Older Butler runs keyed on content alone. Reuse only the same version.
                reservations[artifact] = runs[legacy]
        return reservations

    @staticmethod
    def new_id() -> str:
        return uuid.uuid4().hex


def safe_text(value: object, *, limit: int = 4096) -> str:
    if not isinstance(value, str) or not value or len(value) > limit:
        raise ValueError("Text is missing or too long")
    validate_no_control_characters(value, "publishing text")
    return value


def now() -> float:
    return time.time()
