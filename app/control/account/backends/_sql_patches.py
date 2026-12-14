"""Row-level write statements for the SQL backend.

Callers own the transaction, revision bump and commit; these helpers only
execute the upsert / patch statements in the order they always have.
"""

import json
from typing import Any

import sqlalchemy as sa

from app.platform.runtime.clock import now_ms

from ..commands import AccountPatch, AccountUpsert
from ..enums import AccountStatus
from ..models import AccountRecord
from ..quota_defaults import default_quota_set
from ._sql_schema import accounts_table, build_upsert, row_to_record


async def upsert_items(conn: Any, items: list[AccountUpsert], revision: int, dialect: str) -> int:
    """Insert-or-update *items*; return the number of rows written."""
    ts = now_ms()
    count = 0
    for item in items:
        try:
            token = AccountRecord.model_validate({"token": item.token, "pool": item.pool}).token
        except Exception:
            continue
        pool = item.pool if item.pool in ("basic", "super", "heavy") else "basic"
        qs = default_quota_set(pool)
        row = {
            "token":            token,
            "pool":             pool,
            "status":           "active",
            "created_at":       ts,
            "updated_at":       ts,
            "deleted_at":       None,   # clear soft-delete on re-import
            "tags":             json.dumps(item.tags),
            "quota_auto":       json.dumps(qs.auto.to_dict()),
            "quota_fast":       json.dumps(qs.fast.to_dict()),
            "quota_expert":     json.dumps(qs.expert.to_dict()),
            "quota_heavy":      json.dumps(qs.heavy.to_dict())    if qs.heavy    else "{}",
            "quota_grok_4_3":   json.dumps(qs.grok_4_3.to_dict()) if qs.grok_4_3 else "{}",
            "quota_console":    json.dumps(qs.console.to_dict())   if qs.console  else "{}",
            "usage_use_count":  0,
            "usage_fail_count": 0,
            "usage_sync_count": 0,
            "ext":              json.dumps(item.ext),
            "revision":         revision,
        }
        await conn.execute(build_upsert(dialect, row))
        count += 1
    return count


async def apply_patches(conn: Any, patches: list[AccountPatch], revision: int) -> int:
    """Apply per-field patches under ``SELECT … FOR UPDATE``; return row count."""
    ts = now_ms()
    count = 0
    for patch in patches:
        # S3 修复：SELECT FOR UPDATE 锁行，避免多个并发 patch_accounts
        # 在 read-modify-write 期间互相覆盖（JSON 列 / tags / ext 的 lost-update）。
        # 数值列改用原子表达式 col=col+delta，无需依赖 Python 端计算。
        # SQLite 在 SQL 后端不走这条路径（用 local.py 的 asyncio.Lock 串行化）。
        row = (await conn.execute(
            sa.select(accounts_table)
            .where(accounts_table.c.token == patch.token)
            .with_for_update()
        )).fetchone()
        if row is None:
            continue
        record = row_to_record(row)

        updates: dict[str, Any] = {"updated_at": ts, "revision": revision}
        if patch.pool is not None:
            updates["pool"] = patch.pool
        if patch.status is not None:
            updates["status"] = patch.status.value
        if patch.state_reason is not None:
            updates["state_reason"] = patch.state_reason
        if patch.last_use_at is not None:
            updates["last_use_at"] = patch.last_use_at
        if patch.last_fail_at is not None:
            updates["last_fail_at"] = patch.last_fail_at
        if patch.last_fail_reason is not None:
            updates["last_fail_reason"] = patch.last_fail_reason
        if patch.last_sync_at is not None:
            updates["last_sync_at"] = patch.last_sync_at
        if patch.last_clear_at is not None:
            updates["last_clear_at"] = patch.last_clear_at
        if patch.quota_auto is not None:
            updates["quota_auto"] = json.dumps(patch.quota_auto)
        if patch.quota_fast is not None:
            updates["quota_fast"] = json.dumps(patch.quota_fast)
        if patch.quota_expert is not None:
            updates["quota_expert"] = json.dumps(patch.quota_expert)
        if patch.quota_heavy is not None:
            updates["quota_heavy"] = json.dumps(patch.quota_heavy)
        if patch.quota_grok_4_3 is not None:
            updates["quota_grok_4_3"] = json.dumps(patch.quota_grok_4_3)
        if patch.quota_console is not None:
            updates["quota_console"] = json.dumps(patch.quota_console)
        # S3 修复：数值列使用原子表达式 GREATEST(0, col+delta)，
        # 而不是基于 SELECT 出的旧值在 Python 中算新值。
        # GREATEST 在 MySQL/PostgreSQL 上均原生支持。
        if patch.usage_use_delta is not None:
            delta = int(patch.usage_use_delta)
            updates["usage_use_count"] = sa.text(
                f"GREATEST(0, usage_use_count + {delta})"
            )
        if patch.usage_fail_delta is not None:
            delta = int(patch.usage_fail_delta)
            updates["usage_fail_count"] = sa.text(
                f"GREATEST(0, usage_fail_count + {delta})"
            )
        if patch.usage_sync_delta is not None:
            delta = int(patch.usage_sync_delta)
            updates["usage_sync_count"] = sa.text(
                f"GREATEST(0, usage_sync_count + {delta})"
            )

        tags = list(record.tags)
        if patch.tags is not None:
            tags = patch.tags
        if patch.add_tags:
            for t in patch.add_tags:
                if t not in tags:
                    tags.append(t)
        if patch.remove_tags:
            tags = [t for t in tags if t not in patch.remove_tags]
        updates["tags"] = json.dumps(tags)

        ext = dict(record.ext)
        if patch.ext_merge:
            ext.update(patch.ext_merge)
        if patch.clear_failures:
            for k in ("cooldown_until", "cooldown_reason", "disabled_at",
                      "disabled_reason", "expired_at", "expired_reason",
                      "forbidden_strikes", "console_429_count"):
                ext.pop(k, None)
            updates["status"] = AccountStatus.ACTIVE.value
            updates["usage_fail_count"] = 0
            updates["last_fail_at"] = None
            updates["last_fail_reason"] = None
            updates["state_reason"] = None
        updates["ext"] = json.dumps(ext)

        await conn.execute(
            accounts_table.update()
            .where(accounts_table.c.token == patch.token)
            .values(**updates)
        )
        count += 1
    return count


__all__ = ["apply_patches", "upsert_items"]
