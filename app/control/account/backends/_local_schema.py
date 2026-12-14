"""SQLite schema bootstrap and revision helpers for the local backend.

Kept separate from :mod:`local` so the repository module only contains query
orchestration. The DDL is byte-for-byte the previous inline script.
"""

import sqlite3

TABLE = "accounts"
META_TABLE = "account_meta"

_INIT_SCRIPT = f"""
    CREATE TABLE IF NOT EXISTS {META_TABLE} (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    INSERT OR IGNORE INTO {META_TABLE} VALUES ('revision', '0');

    CREATE TABLE IF NOT EXISTS {TABLE} (
        token              TEXT    NOT NULL PRIMARY KEY,
        pool               TEXT    NOT NULL DEFAULT 'basic',
        status             TEXT    NOT NULL DEFAULT 'active',
        created_at         INTEGER NOT NULL,
        updated_at         INTEGER NOT NULL,
        tags               TEXT    NOT NULL DEFAULT '[]',
        quota_auto         TEXT    NOT NULL DEFAULT '{{}}',
        quota_fast         TEXT    NOT NULL DEFAULT '{{}}',
        quota_expert       TEXT    NOT NULL DEFAULT '{{}}',
        quota_heavy        TEXT    NOT NULL DEFAULT '{{}}',
        quota_grok_4_3     TEXT    NOT NULL DEFAULT '{{}}',
        quota_console      TEXT    NOT NULL DEFAULT '{{}}',
        usage_use_count    INTEGER NOT NULL DEFAULT 0,
        usage_fail_count   INTEGER NOT NULL DEFAULT 0,
        usage_sync_count   INTEGER NOT NULL DEFAULT 0,
        last_use_at        INTEGER,
        last_fail_at       INTEGER,
        last_fail_reason   TEXT,
        last_sync_at       INTEGER,
        last_clear_at      INTEGER,
        state_reason       TEXT,
        deleted_at         INTEGER,
        ext                TEXT    NOT NULL DEFAULT '{{}}',
        revision           INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX IF NOT EXISTS idx_acc_revision
        ON {TABLE} (revision);
    CREATE INDEX IF NOT EXISTS idx_acc_pool_status
        ON {TABLE} (pool, status);
    CREATE INDEX IF NOT EXISTS idx_acc_deleted
        ON {TABLE} (deleted_at) WHERE deleted_at IS NOT NULL;
    CREATE INDEX IF NOT EXISTS idx_acc_live_updated
        ON {TABLE} (updated_at DESC) WHERE deleted_at IS NULL;
"""

#: Columns added after the initial release, ensured on every startup.
_ADDED_COLUMNS = (
    ("quota_grok_4_3", "TEXT NOT NULL DEFAULT '{}'"),
    ("quota_console", "TEXT NOT NULL DEFAULT '{}'"),
)


def init_schema(conn: sqlite3.Connection) -> None:
    """Create tables/indexes and backfill columns added in later releases."""
    conn.executescript(_INIT_SCRIPT)
    for name, ddl in _ADDED_COLUMNS:
        ensure_column(conn, name, ddl)
    conn.commit()


def ensure_column(conn: sqlite3.Connection, name: str, ddl: str) -> None:
    """Add *name* to the accounts table when it is missing (no-op otherwise)."""
    columns = {row[1] for row in conn.execute(f"PRAGMA table_info({TABLE})").fetchall()}
    if name not in columns:
        conn.execute(f"ALTER TABLE {TABLE} ADD COLUMN {name} {ddl}")


def bump_revision(conn: sqlite3.Connection) -> int:
    """Increment and return the global revision counter."""
    conn.execute(
        f"UPDATE {META_TABLE} SET value = CAST(value AS INTEGER) + 1 WHERE key = 'revision'"
    )
    row = conn.execute(
        f"SELECT CAST(value AS INTEGER) FROM {META_TABLE} WHERE key = 'revision'"
    ).fetchone()
    return int(row[0])


def read_revision(conn: sqlite3.Connection) -> int:
    """Return the current global revision counter (0 when unseeded)."""
    row = conn.execute(
        f"SELECT CAST(value AS INTEGER) FROM {META_TABLE} WHERE key = 'revision'"
    ).fetchone()
    return int(row[0]) if row else 0
