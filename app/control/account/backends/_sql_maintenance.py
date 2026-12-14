"""Console quota maintenance for the SQL backend.

Predicates come from :mod:`._console_rules`, so MySQL, PostgreSQL, SQLite and
Redis share one definition of "stale window" / "recoverable lock-out".
Callers own the session and transaction.
"""

import json
from typing import Any

import sqlalchemy as sa

from app.platform.runtime.clock import now_ms

from ._console_rules import (
    console_recovery_cutoff,
    console_recovery_where,
    console_reset_payload,
    console_reset_where,
    strip_expired_marks,
)
from ._sql_schema import TBL_ACCOUNTS, bump_revision


async def reset_console_windows(session: Any, dialect: str) -> int:
    """Reset stale console windows to defaults; return affected row count."""
    now = now_ms()
    where = console_reset_where(dialect, now_param=":now")
    count_sql = sa.text(f"SELECT COUNT(*) FROM {TBL_ACCOUNTS} WHERE {where}")
    update_sql = sa.text(
        f"UPDATE {TBL_ACCOUNTS}"
        " SET quota_console = :reset_json, revision = :rev, updated_at = :now"
        f" WHERE {where}"
    )

    result = await session.execute(count_sql, {"now": now})
    count = result.scalar() or 0
    if count == 0:
        return 0

    rev = await bump_revision(session)
    result = await session.execute(update_sql, {
        "reset_json": json.dumps(console_reset_payload(now)),
        "rev": rev,
        "now": now,
    })
    return result.rowcount or count


async def recover_console_accounts(session: Any, dialect: str) -> int:
    """Reactivate recoverable ``console_429_threshold_exceeded`` accounts."""
    now = now_ms()
    where = console_recovery_where(dialect, threshold_param=":threshold")
    select_sql = sa.text(f"SELECT token, ext FROM {TBL_ACCOUNTS} WHERE {where}")
    update_sql = sa.text(
        f"UPDATE {TBL_ACCOUNTS}"
        " SET status = 'active',"
        "     state_reason = NULL,"
        "     ext = :ext_json,"
        "     revision = :rev,"
        "     updated_at = :now"
        " WHERE token = :token"
    )

    rows = (await session.execute(
        select_sql, {"threshold": console_recovery_cutoff(now)}
    )).fetchall()

    if not rows:
        return 0

    rev = await bump_revision(session)
    count = 0
    for row in rows:
        token = row[0]
        ext_raw = row[1]
        try:
            ext = json.loads(ext_raw) if ext_raw else {}
        except (ValueError, TypeError):
            ext = {}
        await session.execute(update_sql, {
            "ext_json": json.dumps(strip_expired_marks(ext)),
            "rev": rev,
            "now": now,
            "token": token,
        })
        count += 1
    return count


__all__ = ["recover_console_accounts", "reset_console_windows"]
