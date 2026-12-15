"""Read-only OpenCode 2 probe shared with remote scripts. Keep this stdlib-only."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path


def inspect_opencode_database(auth_path: str) -> dict[str, str | bool] | None:
    """Prefer the v2 credential store. Only a missing or v1 database permits file fallback."""
    database = Path(auth_path).with_name("opencode.db")
    try:
        if database.is_symlink() or database.resolve() != database.absolute():
            return {"status": "unavailable"}
        if not database.exists():
            return None
        if not database.is_file() or database.stat().st_uid != os.geteuid():
            return {"status": "unavailable"}
        with closing(sqlite3.connect(database.absolute().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_v2'").fetchone():
                return None
            # Do not return credential values, labels or other integrations.
            keys = {row[0] for row in db.execute("""
                SELECT DISTINCT integration_id FROM credential
                WHERE integration_id IN ('opencode', 'opencode-go')
                  AND json_extract(value, '$.type') = 'key'
                  AND json_type(value, '$.key') = 'text'
                  AND length(trim(json_extract(value, '$.key'))) > 0
            """)}
            # A Console device login can provide Zen or Go access, depending
            # on the workspace. Its presence alone says nothing about a plan.
            console_login = db.execute("""
                SELECT 1 FROM credential
                WHERE integration_id = 'opencode' AND json_extract(value, '$.type') = 'oauth'
                  AND ((json_type(value, '$.access') = 'text' AND length(trim(json_extract(value, '$.access'))) > 0)
                    OR (json_type(value, '$.refresh') = 'text' AND length(trim(json_extract(value, '$.refresh'))) > 0))
                LIMIT 1
            """).fetchone()
            return {
                "status": "unverified", "auth_mode": "database",
                "console_oauth_present": console_login is not None,
                "zen_api_key_present": "opencode" in keys, "go_api_key_present": "opencode-go" in keys,
            }
    except (OSError, sqlite3.Error, ValueError):
        return {"status": "unavailable"}
