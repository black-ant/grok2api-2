"""Batch write statements for the SQLite backend.

Extracted verbatim from the repository so upsert/patch SQL evolution stays in
one place; callers handle connections, locking, revision bumps and commits.
"""

import json
import sqlite3
from typing import Any

from app.platform.runtime.clock import now_ms

from ..commands import AccountPatch, AccountUpsert
from ..enums import AccountStatus
from ..quota_defaults import default_quota_set
from ._local_codec import row_to_record
from ._local_schema import TABLE


def _quota_json_by_pool(pool: str) -> dict[str, str]:
    """Return the serialised default quota windows for *pool*."""
    qs = default_quota_set(pool)
    return {
        "qa": json.dumps(qs.auto.to_dict()),
        "qf": json.dumps(qs.fast.to_dict()),
        "qe": json.dumps(qs.expert.to_dict()),
        "qh": json.dumps(qs.heavy.to_dict()) if qs.heavy else "{}",
        "qg": json.dumps(qs.grok_4_3.to_dict()) if qs.grok_4_3 else "{}",
        "qc": json.dumps(qs.console.to_dict()) if qs.console else "{}",
    }


def upsert_rows(
    conn: sqlite3.Connection,
    items: list[AccountUpsert],
    revision: int,
) -> int:
    """Insert-or-reactivate *items* in one ``executemany``; return row count."""
    ts = now_ms()

    # 按 pool 缓存配额 JSON，避免重复计算（同一 pool 的配额完全相同）
    quota_cache: dict[str, dict[str, str]] = {}

    def _get_quota_json(pool: str) -> dict[str, str]:
        cached = quota_cache.get(pool)
        if cached is None:
            cached = _quota_json_by_pool(pool)
            quota_cache[pool] = cached
        return cached

    rows: list[tuple] = []
    for item in items:
        # 轻量 token 清洗（API 层 _sanitize 已做过完整清洗，此处仅做安全兜底）
        token = str(item.token or "").strip()
        if token.startswith("sso="):
            token = token[4:]
        token = token.encode("ascii", errors="ignore").decode("ascii").strip()
        if not token:
            continue
        pool = item.pool if item.pool in ("basic", "super", "heavy") else "basic"
        q = _get_quota_json(pool)
        rows.append((
            token, pool, ts, ts,
            json.dumps(item.tags),
            q["qa"], q["qf"], q["qe"], q["qh"], q["qg"], q["qc"],
            json.dumps(item.ext),
            revision,
        ))

    if not rows:
        return 0

    conn.executemany(
        f"""
        INSERT INTO {TABLE} (
            token, pool, status, created_at, updated_at,
            tags, quota_auto, quota_fast, quota_expert, quota_heavy, quota_grok_4_3, quota_console,
            usage_use_count, usage_fail_count, usage_sync_count,
            ext, revision
        ) VALUES (
            ?, ?, 'active', ?, ?,
            ?, ?, ?, ?, ?, ?, ?,
            0, 0, 0, ?, ?
        )
        ON CONFLICT(token) DO UPDATE SET
            pool           = excluded.pool,
            status         = 'active',
            deleted_at     = NULL,
            updated_at     = excluded.updated_at,
            tags           = excluded.tags,
            quota_console  = excluded.quota_console,
            ext            = excluded.ext,
            revision       = excluded.revision
        """,
        rows,
    )
    return len(rows)


def patch_rows(
    conn: sqlite3.Connection,
    patches: list[AccountPatch],
    revision: int,
) -> int:
    """Apply per-field patches; return the number of affected rows."""
    ts = now_ms()
    count = 0
    for patch in patches:
        row = conn.execute(
            f"SELECT * FROM {TABLE} WHERE token = ?", (patch.token,)
        ).fetchone()
        if row is None:
            continue
        record = row_to_record(row)

        sets: dict[str, Any] = {"updated_at": ts, "revision": revision}

        if patch.pool is not None:
            sets["pool"] = patch.pool
        if patch.status is not None:
            sets["status"] = patch.status.value
        if patch.state_reason is not None:
            sets["state_reason"] = patch.state_reason
        if patch.last_use_at is not None:
            sets["last_use_at"] = patch.last_use_at
        if patch.last_fail_at is not None:
            sets["last_fail_at"] = patch.last_fail_at
        if patch.last_fail_reason is not None:
            sets["last_fail_reason"] = patch.last_fail_reason
        if patch.last_sync_at is not None:
            sets["last_sync_at"] = patch.last_sync_at
        if patch.last_clear_at is not None:
            sets["last_clear_at"] = patch.last_clear_at

        # Usage counters (delta).
        if patch.usage_use_delta is not None:
            sets["usage_use_count"] = max(0, record.usage_use_count + patch.usage_use_delta)
        if patch.usage_fail_delta is not None:
            sets["usage_fail_count"] = max(0, record.usage_fail_count + patch.usage_fail_delta)
        if patch.usage_sync_delta is not None:
            sets["usage_sync_count"] = max(0, record.usage_sync_count + patch.usage_sync_delta)

        # Quota windows.
        if patch.quota_auto is not None:
            sets["quota_auto"] = json.dumps(patch.quota_auto)
        if patch.quota_fast is not None:
            sets["quota_fast"] = json.dumps(patch.quota_fast)
        if patch.quota_expert is not None:
            sets["quota_expert"] = json.dumps(patch.quota_expert)
        if patch.quota_heavy is not None:
            sets["quota_heavy"] = json.dumps(patch.quota_heavy)
        if patch.quota_grok_4_3 is not None:
            sets["quota_grok_4_3"] = json.dumps(patch.quota_grok_4_3)
        if patch.quota_console is not None:
            sets["quota_console"] = json.dumps(patch.quota_console)

        # Tags — use set arithmetic to avoid O(n×m) membership tests.
        tag_set: set[str] = set(record.tags)
        if patch.tags is not None:
            tag_set = set(patch.tags)
        if patch.add_tags:
            tag_set.update(patch.add_tags)
        if patch.remove_tags:
            tag_set.difference_update(patch.remove_tags)
        sets["tags"] = json.dumps(sorted(tag_set))

        # ext merge.
        ext = dict(record.ext)
        if patch.ext_merge:
            ext.update(patch.ext_merge)
        if patch.clear_failures:
            for k in ("cooldown_until", "cooldown_reason", "disabled_at",
                      "disabled_reason", "expired_at", "expired_reason",
                      "forbidden_strikes", "console_429_count"):
                ext.pop(k, None)
            sets["status"] = AccountStatus.ACTIVE.value
            sets["usage_fail_count"] = 0
            sets["last_fail_at"] = None
            sets["last_fail_reason"] = None
            sets["state_reason"] = None
        sets["ext"] = json.dumps(ext)

        col_sql = ", ".join(f"{k} = :{k}" for k in sets)
        conn.execute(
            f"UPDATE {TABLE} SET {col_sql} WHERE token = :_token",
            {**sets, "_token": patch.token},
        )
        count += conn.execute("SELECT changes()").fetchone()[0]
    return count
