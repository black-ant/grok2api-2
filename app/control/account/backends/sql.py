"""Shared SQLAlchemy-based backend for MySQL and PostgreSQL.

Both dialects share the same table schema and query logic;
only the DDL fragments and upsert syntax differ.
"""

import asyncio

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from app.platform.runtime.clock import now_ms
from ..commands import AccountPatch, AccountUpsert, BulkReplacePoolCommand, ListAccountsQuery
from ..models import (
    AccountChangeSet,
    AccountMutationResult,
    AccountPage,
    AccountRecord,
    RuntimeSnapshot,
)
from ._sql_engine import (
    create_mysql_engine,
    create_pgsql_engine,
    evict_cached_engine as _evict_cached_engine,
)
from ._sql_maintenance import recover_console_accounts, reset_console_windows
from ._sql_patches import apply_patches, upsert_items
from ._sql_schema import (
    accounts_table,
    bump_revision,
    initialize_schema,
    read_revision,
    row_to_record,
)


class SqlAccountRepository:
    """Async SQLAlchemy-based repository for MySQL / PostgreSQL."""

    def __init__(
        self,
        engine: AsyncEngine,
        *,
        dialect: str = "mysql",
        dispose_engine: bool = True,
    ) -> None:
        self._engine       = engine
        self._dialect      = dialect   # "mysql" | "postgresql"
        self._session      = async_sessionmaker(engine, expire_on_commit=False)
        self._dispose_engine = dispose_engine
        self._initialized  = False
        self._init_lock    = asyncio.Lock()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def _ensure_initialized(self) -> None:
        """Idempotent: create tables + seed revision row if not already done.

        Safe to call on every request — short-circuits after first success so
        repeated calls cost only an asyncio lock check.  This allows the
        repository to self-initialise even when the ASGI lifespan is not
        executed (e.g. Vercel serverless cold-starts).
        """
        if self._initialized:
            return
        async with self._init_lock:
            if self._initialized:
                return
            await self._do_initialize()
            self._initialized = True

    async def _do_initialize(self) -> None:
        async with self._engine.begin() as conn:
            await initialize_schema(conn, self._dialect)

    async def initialize(self) -> None:
        await self._ensure_initialized()

    async def get_revision(self) -> int:
        await self._ensure_initialized()
        async with self._engine.connect() as conn:
            return await read_revision(conn)

    async def runtime_snapshot(self) -> RuntimeSnapshot:
        await self._ensure_initialized()
        async with self._engine.connect() as conn:
            rev = await read_revision(conn)
            rows = (await conn.execute(
                sa.select(accounts_table).where(accounts_table.c.deleted_at.is_(None))
            )).fetchall()
            return RuntimeSnapshot(revision=rev, items=[row_to_record(r) for r in rows])

    async def scan_changes(
        self,
        since_revision: int,
        *,
        limit: int = 5000,
    ) -> AccountChangeSet:
        await self._ensure_initialized()
        async with self._engine.connect() as conn:
            rev = await read_revision(conn)
            rows = (await conn.execute(
                sa.select(accounts_table)
                .where(accounts_table.c.revision > since_revision)
                .order_by(accounts_table.c.revision)
                .limit(limit)
            )).fetchall()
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
            return AccountChangeSet(
                revision=rev,
                batch_max_revision=batch_max_rev,
                items=items,
                deleted_tokens=deleted,
                has_more=len(rows) == limit,
            )

    async def upsert_accounts(
        self,
        items: list[AccountUpsert],
    ) -> AccountMutationResult:
        if not items:
            return AccountMutationResult()
        await self._ensure_initialized()
        async with self._engine.begin() as conn:
            rev = await bump_revision(conn)
            count = await upsert_items(conn, items, rev, self._dialect)
            return AccountMutationResult(upserted=count, revision=rev)

    async def patch_accounts(
        self,
        patches: list[AccountPatch],
    ) -> AccountMutationResult:
        if not patches:
            return AccountMutationResult()
        await self._ensure_initialized()
        async with self._engine.begin() as conn:
            rev = await bump_revision(conn)
            count = await apply_patches(conn, patches, rev)
            return AccountMutationResult(patched=count, revision=rev)

    async def delete_accounts(
        self,
        tokens: list[str],
    ) -> AccountMutationResult:
        if not tokens:
            return AccountMutationResult()
        await self._ensure_initialized()
        async with self._engine.begin() as conn:
            rev = await bump_revision(conn)
            ts  = now_ms()
            result = await conn.execute(
                accounts_table.update()
                .where(
                    accounts_table.c.token.in_(tokens),
                    accounts_table.c.deleted_at.is_(None),
                )
                .values(deleted_at=ts, updated_at=ts, revision=rev)
            )
            return AccountMutationResult(deleted=result.rowcount, revision=rev)

    async def get_accounts(
        self,
        tokens: list[str],
    ) -> list[AccountRecord]:
        if not tokens:
            return []
        await self._ensure_initialized()
        async with self._engine.connect() as conn:
            rows = (await conn.execute(
                sa.select(accounts_table).where(accounts_table.c.token.in_(tokens))
            )).fetchall()
            return [row_to_record(r) for r in rows]

    async def list_accounts(
        self,
        query: ListAccountsQuery,
    ) -> AccountPage:
        await self._ensure_initialized()
        async with self._engine.connect() as conn:
            stmt = sa.select(accounts_table)
            if not query.include_deleted:
                stmt = stmt.where(accounts_table.c.deleted_at.is_(None))
            if query.pool:
                stmt = stmt.where(accounts_table.c.pool == query.pool)
            if query.status:
                stmt = stmt.where(accounts_table.c.status == query.status.value)

            total_row = (await conn.execute(
                sa.select(sa.func.count()).select_from(stmt.subquery())
            )).scalar()
            total = int(total_row or 0)

            sort_col = getattr(accounts_table.c, query.sort_by, accounts_table.c.updated_at)
            if query.sort_desc:
                stmt = stmt.order_by(sort_col.desc())
            else:
                stmt = stmt.order_by(sort_col.asc())
            offset = (query.page - 1) * query.page_size
            stmt = stmt.limit(query.page_size).offset(offset)

            rows = (await conn.execute(stmt)).fetchall()
            rev  = await read_revision(conn)
            return AccountPage(
                items=[row_to_record(r) for r in rows],
                total=total,
                page=query.page,
                page_size=query.page_size,
                total_pages=max(1, (total + query.page_size - 1) // query.page_size),
                revision=rev,
            )

    async def replace_pool(
        self,
        command: BulkReplacePoolCommand,
    ) -> AccountMutationResult:
        await self._ensure_initialized()
        async with self._engine.begin() as conn:
            rev = await bump_revision(conn)
            ts  = now_ms()
            del_result = await conn.execute(
                accounts_table.update()
                .where(
                    accounts_table.c.pool == command.pool,
                    accounts_table.c.deleted_at.is_(None),
                )
                .values(deleted_at=ts, updated_at=ts, revision=rev)
            )
            deleted = del_result.rowcount

        upserted_result = await self.upsert_accounts(command.upserts)
        return AccountMutationResult(
            upserted=upserted_result.upserted,
            deleted=deleted,
            revision=upserted_result.revision,
        )

    async def reset_expired_console_windows(self) -> int:
        """Batch-reset stale console quotas.

        The predicate is rendered from :mod:`._console_rules` so MySQL,
        PostgreSQL, SQLite and Redis share one definition.
        """
        await self._ensure_initialized()
        async with self._session() as session:
            async with session.begin():
                return await reset_console_windows(session, self._dialect)

    async def recover_console_expired_accounts(self) -> int:
        """Auto-recover console 429 EXPIRED accounts with successful history.

        Conditions live in :mod:`._console_rules` (single source of truth).
        """
        await self._ensure_initialized()
        async with self._session() as session:
            async with session.begin():
                return await recover_console_accounts(session, self._dialect)

    async def close(self) -> None:
        """Dispose the SQLAlchemy connection pool."""
        if self._dispose_engine:
            _evict_cached_engine(self._engine)
            await self._engine.dispose()



__all__ = ["SqlAccountRepository", "create_mysql_engine", "create_pgsql_engine"]
