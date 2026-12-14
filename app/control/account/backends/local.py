"""SQLite account repository (WAL mode, single-process default backend)."""

import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from app.platform.runtime.clock import now_ms
from ..commands import AccountPatch, AccountUpsert, BulkReplacePoolCommand, ListAccountsQuery
from ..enums import AccountStatus
from ..models import (
    AccountChangeSet,
    AccountMutationResult,
    AccountPage,
    AccountRecord,
    RuntimeSnapshot,
)
from ._console_rules import (
    console_recovery_cutoff,
    console_recovery_where,
    console_reset_payload,
    console_reset_where,
    strip_expired_marks,
)
from ._local_codec import (
    row_to_record,
    row_to_token_payload,
    token_payload_select_sql,
)
from ._local_mutations import patch_rows, upsert_rows
from ._local_schema import TABLE as _TBL
from ._local_schema import bump_revision, init_schema, read_revision


class LocalAccountRepository:
    """SQLite-backed account repository."""

    def __init__(self, db_path: Path) -> None:
        self._path = Path(db_path)
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
        except sqlite3.OperationalError:
            # WAL 模式在 NFS / 某些 Docker bind mount 文件系统上不支持，
            # 静默 fallback 到默认 DELETE journal mode，功能不受影响。
            pass
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_sync(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn:
            init_schema(conn)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def initialize(self) -> None:
        async with self._lock:
            await asyncio.to_thread(self._init_sync)

    async def get_revision(self) -> int:
        def _sync() -> int:
            with closing(self._connect()) as conn:
                return read_revision(conn)
        return await asyncio.to_thread(_sync)

    async def runtime_snapshot(self) -> RuntimeSnapshot:
        def _sync() -> RuntimeSnapshot:
            with closing(self._connect()) as conn:
                rev = read_revision(conn)
                rows = conn.execute(
                    f"SELECT * FROM {_TBL} WHERE deleted_at IS NULL"
                ).fetchall()
                return RuntimeSnapshot(
                    revision=rev,
                    items=[row_to_record(r) for r in rows],
                )
        return await asyncio.to_thread(_sync)

    async def scan_changes(
        self,
        since_revision: int,
        *,
        limit: int = 5000,
    ) -> AccountChangeSet:
        def _sync() -> AccountChangeSet:
            with closing(self._connect()) as conn:
                rev = read_revision(conn)
                rows = conn.execute(
                    f"SELECT * FROM {_TBL} WHERE revision > ? ORDER BY revision LIMIT ?",
                    (since_revision, limit),
                ).fetchall()
                items: list[AccountRecord] = []
                deleted: list[str] = []
                batch_max_rev = 0
                for row in rows:
                    r = row_to_record(row)
                    if r.revision > batch_max_rev:
                        batch_max_rev = r.revision
                    if r.is_deleted():
                        deleted.append(r.token)
                    else:
                        items.append(r)
                has_more = len(rows) == limit
                return AccountChangeSet(
                    revision=rev,
                    batch_max_revision=batch_max_rev,
                    items=items,
                    deleted_tokens=deleted,
                    has_more=has_more,
                )
        return await asyncio.to_thread(_sync)

    async def upsert_accounts(
        self,
        items: list[AccountUpsert],
    ) -> AccountMutationResult:
        if not items:
            return AccountMutationResult()

        def _sync() -> AccountMutationResult:
            with closing(self._connect()) as conn:
                rev   = bump_revision(conn)
                count = upsert_rows(conn, items, rev)
                conn.commit()
                return AccountMutationResult(upserted=count, revision=rev)

        async with self._lock:
            return await asyncio.to_thread(_sync)

    async def patch_accounts(
        self,
        patches: list[AccountPatch],
    ) -> AccountMutationResult:
        if not patches:
            return AccountMutationResult()

        def _sync() -> AccountMutationResult:
            with closing(self._connect()) as conn:
                rev   = bump_revision(conn)
                count = patch_rows(conn, patches, rev)
                conn.commit()
                return AccountMutationResult(patched=count, revision=rev)

        async with self._lock:
            return await asyncio.to_thread(_sync)

    async def delete_accounts(
        self,
        tokens: list[str],
    ) -> AccountMutationResult:
        if not tokens:
            return AccountMutationResult()

        def _sync() -> AccountMutationResult:
            ts = now_ms()
            with closing(self._connect()) as conn:
                rev = bump_revision(conn)
                conn.executemany(
                    f"UPDATE {_TBL} SET deleted_at = ?, updated_at = ?, revision = ? "
                    f"WHERE token = ? AND deleted_at IS NULL",
                    [(ts, ts, rev, t) for t in tokens],
                )
                count = conn.execute("SELECT changes()").fetchone()[0]
                conn.commit()
                return AccountMutationResult(deleted=count, revision=rev)

        async with self._lock:
            return await asyncio.to_thread(_sync)

    async def get_accounts(
        self,
        tokens: list[str],
    ) -> list[AccountRecord]:
        if not tokens:
            return []

        def _sync() -> list[AccountRecord]:
            with closing(self._connect()) as conn:
                placeholders = ",".join("?" * len(tokens))
                rows = conn.execute(
                    f"SELECT * FROM {_TBL} WHERE token IN ({placeholders})",
                    tokens,
                ).fetchall()
                return [row_to_record(r) for r in rows]

        return await asyncio.to_thread(_sync)

    async def list_accounts(
        self,
        query: ListAccountsQuery,
    ) -> AccountPage:
        def _sync() -> AccountPage:
            with closing(self._connect()) as conn:
                where_parts: list[str] = []
                params: list[Any] = []

                if not query.include_deleted:
                    where_parts.append("deleted_at IS NULL")
                if query.pool:
                    where_parts.append("pool = ?")
                    params.append(query.pool)
                if query.status:
                    where_parts.append("status = ?")
                    params.append(query.status.value)

                where_sql = ("WHERE " + " AND ".join(where_parts)) if where_parts else ""
                order_dir = "DESC" if query.sort_desc else "ASC"
                # Allow only known column names to prevent injection.
                safe_sort = query.sort_by if query.sort_by in {
                    "updated_at", "created_at", "last_use_at", "token",
                    "usage_use_count", "usage_fail_count",
                } else "updated_at"
                order_sql = f"ORDER BY {safe_sort} {order_dir}"

                total = conn.execute(
                    f"SELECT COUNT(*) FROM {_TBL} {where_sql}", params
                ).fetchone()[0]

                offset = (query.page - 1) * query.page_size
                rows = conn.execute(
                    f"SELECT * FROM {_TBL} {where_sql} {order_sql} "
                    f"LIMIT ? OFFSET ?",
                    params + [query.page_size, offset],
                ).fetchall()
                items = [row_to_record(r) for r in rows]
                total_pages = max(1, (total + query.page_size - 1) // query.page_size)
                rev = read_revision(conn)
                return AccountPage(
                    items=items,
                    total=total,
                    page=query.page,
                    page_size=query.page_size,
                    total_pages=total_pages,
                    revision=rev,
                )

        return await asyncio.to_thread(_sync)

    @classmethod
    def _token_payload_select_sql(cls) -> str:
        """Admin-list query with quota windows flattened in SQL."""
        return token_payload_select_sql(_TBL)

    async def list_token_payloads(self) -> list[dict[str, Any]]:
        """Return the compact payload needed by the admin account list."""

        def _sync() -> list[dict[str, Any]]:
            with closing(self._connect()) as conn:
                cursor = conn.execute(self._token_payload_select_sql())
                return [row_to_token_payload(r) for r in cursor]

        return await asyncio.to_thread(_sync)

    async def list_invalid_tokens(self) -> list[str]:
        def _sync() -> list[str]:
            with closing(self._connect()) as conn:
                rows = conn.execute(
                    f"""
                    SELECT token
                    FROM {_TBL}
                    WHERE deleted_at IS NULL
                      AND status NOT IN (?, ?, ?, ?)
                    ORDER BY updated_at DESC
                    """,
                    (
                        AccountStatus.ACTIVE.value,
                        AccountStatus.COOLING.value,
                        AccountStatus.DISABLED.value,
                        AccountStatus.EXPIRED.value,  # EXPIRED 是配额误判，不当作垃圾删除
                    ),
                )
                return [row["token"] for row in rows]

        return await asyncio.to_thread(_sync)

    async def purge_deleted_accounts(
        self,
        *,
        deleted_before_ms: int,
        batch_size: int = 5000,
        vacuum: bool = True,
    ) -> int:
        def _sync() -> int:
            total = 0
            limit = max(1, int(batch_size))
            with closing(self._connect()) as conn:
                while True:
                    rows = conn.execute(
                        f"""
                        SELECT token
                        FROM {_TBL}
                        WHERE deleted_at IS NOT NULL
                          AND deleted_at < ?
                        ORDER BY deleted_at
                        LIMIT ?
                        """,
                        (deleted_before_ms, limit),
                    ).fetchall()
                    if not rows:
                        break
                    cursor = conn.executemany(
                        f"DELETE FROM {_TBL} WHERE token = ?",
                        [(row["token"],) for row in rows],
                    )
                    affected = cursor.rowcount if cursor.rowcount >= 0 else len(rows)
                    total += int(affected)
                    conn.commit()
                    if affected <= 0:
                        break
                if total > 0 and vacuum:
                    conn.execute("VACUUM")
            return total

        async with self._lock:
            return await asyncio.to_thread(_sync)

    async def replace_pool(
        self,
        command: BulkReplacePoolCommand,
    ) -> AccountMutationResult:
        def _sync() -> AccountMutationResult:
            ts = now_ms()
            with closing(self._connect()) as conn:
                rev = bump_revision(conn)
                # Soft-delete all existing accounts in the pool.
                conn.execute(
                    f"UPDATE {_TBL} SET deleted_at = ?, updated_at = ?, revision = ? "
                    f"WHERE pool = ? AND deleted_at IS NULL",
                    (ts, ts, rev, command.pool),
                )
                deleted = conn.execute("SELECT changes()").fetchone()[0]
                # Bump revision again for upserts.
                rev = bump_revision(conn)
                upserted = upsert_rows(conn, command.upserts, rev)
                conn.commit()
                return AccountMutationResult(
                    upserted=upserted, deleted=deleted, revision=rev
                )

        async with self._lock:
            return await asyncio.to_thread(_sync)

    async def reset_expired_console_windows(self) -> int:
        """Batch-reset stale console quotas via direct SQL.

        The predicate is rendered from :mod:`._console_rules` so the SQLite,
        MySQL, PostgreSQL and Redis backends cannot drift apart.
        """
        def _sync() -> int:
            with closing(self._connect()) as conn:
                now = now_ms()
                where = console_reset_where("sqlite", now_param="?")
                count = conn.execute(
                    f"SELECT COUNT(*) FROM {_TBL} WHERE {where}",
                    (now, now),
                ).fetchone()[0]
                if count == 0:
                    return 0

                rev = bump_revision(conn)
                conn.execute(
                    f"""
                    UPDATE {_TBL}
                    SET quota_console = ?, revision = ?, updated_at = ?
                    WHERE {where}
                    """,
                    (json.dumps(console_reset_payload(now)), rev, now, now, now),
                )
                affected = conn.execute("SELECT changes()").fetchone()[0]
                conn.commit()
                return affected

        async with self._lock:
            return await asyncio.to_thread(_sync)

    async def recover_console_expired_accounts(self) -> int:
        """Auto-recover console 429 EXPIRED accounts with successful history.

        Conditions live in :mod:`._console_rules` (single source of truth).
        """
        def _sync() -> int:
            with closing(self._connect()) as conn:
                now = now_ms()
                where = console_recovery_where("sqlite", threshold_param="?")
                rows = conn.execute(
                    f"SELECT token, ext FROM {_TBL} WHERE {where}",
                    (console_recovery_cutoff(now),),
                ).fetchall()

                if not rows:
                    return 0

                rev = bump_revision(conn)
                for token, ext_raw in rows:
                    try:
                        ext = json.loads(ext_raw) if ext_raw else {}
                    except (ValueError, TypeError):
                        ext = {}
                    conn.execute(
                        f"""
                        UPDATE {_TBL}
                        SET status = 'active',
                            state_reason = NULL,
                            ext = ?,
                            revision = ?,
                            updated_at = ?
                        WHERE token = ?
                        """,
                        (json.dumps(strip_expired_marks(ext)), rev, now, token),
                    )
                conn.commit()
                return len(rows)

        async with self._lock:
            return await asyncio.to_thread(_sync)

    async def close(self) -> None:
        """No-op for SQLite — connections are opened and closed per operation."""


__all__ = ["LocalAccountRepository"]
