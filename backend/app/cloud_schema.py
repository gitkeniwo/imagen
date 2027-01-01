"""Cloud-only SQLite tables (never created in local mode)."""
from __future__ import annotations

import sqlite3

from .db import get_conn

CLOUD_SCHEMA = """
CREATE TABLE IF NOT EXISTS auth_passkeys (
    id            TEXT PRIMARY KEY,
    credential_id BLOB UNIQUE NOT NULL,
    public_key    BLOB NOT NULL,
    sign_count    INTEGER NOT NULL DEFAULT 0,
    name          TEXT NOT NULL,
    transports    TEXT,
    backed_up     INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL,
    last_used_at  TEXT
);

CREATE TABLE IF NOT EXISTS auth_sessions (
    id            TEXT PRIMARY KEY,
    token_hash    TEXT UNIQUE NOT NULL,
    kind          TEXT NOT NULL,
    passkey_id    TEXT,
    name          TEXT,
    created_at    TEXT NOT NULL,
    expires_at    TEXT NOT NULL,
    last_seen_at  TEXT
);

CREATE TABLE IF NOT EXISTS auth_tokens (
    id            TEXT PRIMARY KEY,
    token_hash    TEXT UNIQUE NOT NULL,
    last4         TEXT NOT NULL,
    name          TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    expires_at    TEXT,
    last_used_at  TEXT
);

CREATE TABLE IF NOT EXISTS auth_state (
    id            INTEGER PRIMARY KEY CHECK (id = 1),
    recovery_hash TEXT,
    setup_done    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS pending_object_deletes (
    sha256        TEXT PRIMARY KEY,
    ext           TEXT NOT NULL,
    byte_size     INTEGER NOT NULL,
    delete_after  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_usage (
    day           TEXT PRIMARY KEY,
    count         INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS upload_refs (
    source_library_id TEXT NOT NULL,
    kind              TEXT NOT NULL,
    source_id         INTEGER NOT NULL,
    fingerprint       TEXT NOT NULL,
    target_id         INTEGER NOT NULL,
    uploaded_at       TEXT NOT NULL,
    PRIMARY KEY (source_library_id, kind, source_id, fingerprint)
);
"""

DEFAULT_DAILY_LIMIT = "100"


def init_cloud_schema(conn: sqlite3.Connection | None = None) -> None:
    """Create cloud-only tables and initialize default settings."""
    if conn is not None:
        _apply(conn)
        return
    with get_conn() as own_conn:
        _apply(own_conn)


def _rekey_upload_refs(conn: sqlite3.Connection) -> None:
    """Development databases made before the fingerprint joined the primary key."""
    keyed = {row[1] for row in conn.execute("PRAGMA table_info(upload_refs)") if row[5]}
    if not keyed or "fingerprint" in keyed:
        return
    create = CLOUD_SCHEMA[CLOUD_SCHEMA.index("CREATE TABLE IF NOT EXISTS upload_refs") :]
    conn.executescript(
        "BEGIN; ALTER TABLE upload_refs RENAME TO upload_refs_old;"
        + create
        + "INSERT INTO upload_refs SELECT * FROM upload_refs_old;"
        "DROP TABLE upload_refs_old; COMMIT;"
    )


def _apply(conn: sqlite3.Connection) -> None:
    _rekey_upload_refs(conn)
    conn.executescript(CLOUD_SCHEMA)
    conn.execute(
        """INSERT INTO settings (key, value) VALUES ('daily_limit', ?)
           ON CONFLICT(key) DO UPDATE SET
               value = CASE WHEN value IS NULL OR value = '' THEN excluded.value ELSE value END""",
        (DEFAULT_DAILY_LIMIT,),
    )
    conn.execute(
        "INSERT OR IGNORE INTO auth_state (id, recovery_hash, setup_done) VALUES (1, NULL, 0)"
    )
