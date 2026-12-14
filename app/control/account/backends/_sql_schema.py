"""SQLAlchemy table metadata, migrations and row conversion.

Shared by every MySQL / PostgreSQL code path; the repository module only
orchestrates transactions.
"""

import json
from typing import Any

import sqlalchemy as sa

from ..models import AccountRecord

TBL_ACCOUNTS = "accounts"
TBL_META = "account_meta"

metadata = sa.MetaData()

accounts_table = sa.Table(
    TBL_ACCOUNTS,
    metadata,
    sa.Column("token",            sa.String(512), primary_key=True),
    sa.Column("pool",             sa.Text,    nullable=False, default="basic"),
    sa.Column("status",           sa.Text,    nullable=False, default="active"),
    sa.Column("created_at",       sa.BigInteger, nullable=False),
    sa.Column("updated_at",       sa.BigInteger, nullable=False),
    sa.Column("tags",             sa.Text,    nullable=False, default="[]"),
    sa.Column("quota_auto",       sa.Text,    nullable=False, default="{}"),
    sa.Column("quota_fast",       sa.Text,    nullable=False, default="{}"),
    sa.Column("quota_expert",     sa.Text,    nullable=False, default="{}"),
    sa.Column("quota_heavy",      sa.Text,    nullable=False, default="{}"),
    sa.Column("quota_grok_4_3",   sa.Text,    nullable=False, default="{}"),
    sa.Column("quota_console",    sa.Text,    nullable=False, default="{}"),
    sa.Column("usage_use_count",  sa.Integer, nullable=False, default=0),
    sa.Column("usage_fail_count", sa.Integer, nullable=False, default=0),
    sa.Column("usage_sync_count", sa.Integer, nullable=False, default=0),
    sa.Column("last_use_at",      sa.BigInteger),
    sa.Column("last_fail_at",     sa.BigInteger),
    sa.Column("last_fail_reason", sa.Text),
    sa.Column("last_sync_at",     sa.BigInteger),
    sa.Column("last_clear_at",    sa.BigInteger),
    sa.Column("state_reason",     sa.Text),
    sa.Column("deleted_at",       sa.BigInteger),
    sa.Column("ext",              sa.Text,    nullable=False, default="{}"),
    sa.Column("revision",         sa.BigInteger, nullable=False, default=0),
)

meta_table = sa.Table(
    TBL_META,
    metadata,
    sa.Column("key",   sa.String(128), primary_key=True),
    sa.Column("value", sa.Text, nullable=False),
)


def row_to_record(row: Any) -> AccountRecord:
    """Deserialise a ``SELECT *`` row into an :class:`AccountRecord`."""
    d = dict(row._mapping)
    d["tags"] = json.loads(d.get("tags") or "[]")
    heavy_raw = d.pop("quota_heavy", "{}") or "{}"
    grok_4_3_raw = d.pop("quota_grok_4_3", "{}") or "{}"
    console_raw = d.pop("quota_console", "{}") or "{}"
    heavy_dict = json.loads(heavy_raw)
    grok_4_3_dict = json.loads(grok_4_3_raw)
    console_dict = json.loads(console_raw)
    d["quota"] = {
        "auto": json.loads(d.pop("quota_auto", "{}") or "{}"),
        "fast": json.loads(d.pop("quota_fast", "{}") or "{}"),
        "expert": json.loads(d.pop("quota_expert", "{}") or "{}"),
        **({"heavy": heavy_dict} if heavy_dict else {}),
        **({"grok_4_3": grok_4_3_dict} if grok_4_3_dict else {}),
        **({"console": console_dict} if console_dict else {}),
    }
    d["ext"] = json.loads(d.get("ext") or "{}")
    return AccountRecord.model_validate(d)


async def bump_revision(conn: Any) -> int:
    """Increment and return the global revision counter (inside a transaction)."""
    await conn.execute(
        meta_table.update()
        .where(meta_table.c.key == "revision")
        .values(value=sa.cast(
            sa.cast(meta_table.c.value, sa.BigInteger) + 1, sa.Text
        ))
    )
    row = await conn.execute(
        sa.select(meta_table.c.value).where(meta_table.c.key == "revision")
    )
    return int(row.scalar())


async def read_revision(conn: Any) -> int:
    """Return the current global revision counter (0 when unseeded)."""
    row = await conn.execute(
        sa.select(meta_table.c.value).where(meta_table.c.key == "revision")
    )
    v = row.scalar()
    return int(v) if v else 0


def build_upsert(dialect: str, row: dict[str, Any]):
    """Build the dialect-specific insert-or-update statement for one row."""
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
        stmt = insert(accounts_table).values(**row)
        # On conflict, update all columns except token and created_at.
        update_cols = {k: stmt.excluded[k] for k in row if k not in ("token", "created_at")}
        return stmt.on_conflict_do_update(index_elements=["token"], set_=update_cols)
    else:
        # MySQL
        from sqlalchemy.dialects.mysql import insert
        stmt = insert(accounts_table).values(**row)
        update_cols = {k: stmt.inserted[k] for k in row if k not in ("token", "created_at")}
        return stmt.on_duplicate_key_update(**update_cols)


async def table_columns(conn: Any, dialect: str, table: str) -> set[str]:
    """Return the lower-cased column names of *table*."""
    if dialect == "postgresql":
        rows = await conn.execute(
            sa.text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = :t"
            ),
            {"t": table},
        )
    else:
        rows = await conn.execute(
            sa.text(
                "SELECT COLUMN_NAME FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = :t"
            ),
            {"t": table},
        )
    return {str(r[0]).lower() for r in rows.fetchall()}


async def ensure_columns(conn: Any, dialect: str) -> None:
    """Idempotent ALTER TABLE migrations for columns added after the initial schema."""
    existing = await table_columns(conn, dialect, TBL_ACCOUNTS)
    if "quota_grok_4_3" not in existing:
        if dialect == "mysql":
            await conn.exec_driver_sql(
                f"ALTER TABLE {TBL_ACCOUNTS} "
                f"ADD COLUMN quota_grok_4_3 TEXT"
            )
            await conn.exec_driver_sql(
                f"UPDATE {TBL_ACCOUNTS} "
                f"SET quota_grok_4_3 = '{{}}' "
                f"WHERE quota_grok_4_3 IS NULL"
            )
            await conn.exec_driver_sql(
                f"ALTER TABLE {TBL_ACCOUNTS} "
                f"MODIFY COLUMN quota_grok_4_3 TEXT NOT NULL"
            )
        else:
            await conn.exec_driver_sql(
                f"ALTER TABLE {TBL_ACCOUNTS} "
                f"ADD COLUMN quota_grok_4_3 TEXT NOT NULL DEFAULT '{{}}'"
            )
    if "quota_console" not in existing:
        if dialect == "mysql":
            await conn.exec_driver_sql(
                f"ALTER TABLE {TBL_ACCOUNTS} "
                f"ADD COLUMN quota_console TEXT"
            )
            await conn.exec_driver_sql(
                f"UPDATE {TBL_ACCOUNTS} "
                f"SET quota_console = '{{}}' "
                f"WHERE quota_console IS NULL"
            )
            await conn.exec_driver_sql(
                f"ALTER TABLE {TBL_ACCOUNTS} "
                f"MODIFY COLUMN quota_console TEXT NOT NULL"
            )
        else:
            await conn.exec_driver_sql(
                f"ALTER TABLE {TBL_ACCOUNTS} "
                f"ADD COLUMN quota_console TEXT NOT NULL DEFAULT '{{}}'"
            )


async def initialize_schema(conn: Any, dialect: str) -> None:
    """Create tables, backfill new columns and seed the revision row."""
    await conn.run_sync(metadata.create_all)
    await ensure_columns(conn, dialect)
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        await conn.execute(
            pg_insert(meta_table)
            .values(key="revision", value="0")
            .on_conflict_do_nothing()
        )
    else:
        from sqlalchemy.dialects.mysql import insert as my_insert
        await conn.execute(
            my_insert(meta_table)
            .values(key="revision", value="0")
            .on_duplicate_key_update(value="0")
        )


__all__ = [
    "TBL_ACCOUNTS",
    "TBL_META",
    "accounts_table",
    "build_upsert",
    "bump_revision",
    "ensure_columns",
    "initialize_schema",
    "meta_table",
    "metadata",
    "read_revision",
    "row_to_record",
    "table_columns",
]
