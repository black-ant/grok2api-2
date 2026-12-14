"""Redis account repository.

Layout:
  accounts:rev                 — STRING  global revision counter
  accounts:record:<token>      — HASH    flattened AccountRecord fields
  accounts:pool:<pool>         — SET     token members per pool (live)
  accounts:revision_log        — ZSET    token → revision (for scan_changes)
"""

import json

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
from redis.asyncio import Redis

from ..quota_defaults import default_quota_set
from ._console_rules import (
    console_reset_payload,
    is_console_window_expired,
    should_recover_console_account,
    strip_expired_marks,
)
from ._redis_codec import hash_field, hash_to_record, record_to_hash

_KEY_REV      = "accounts:rev"
_KEY_RECORD   = "accounts:record:{token}"
_KEY_POOL     = "accounts:pool:{pool}"
_KEY_REV_LOG  = "accounts:revision_log"


def _record_key(token: str) -> str:
    return f"accounts:record:{token}"


def _pool_key(pool: str) -> str:
    return f"accounts:pool:{pool}"


class RedisAccountRepository:
    """Redis-backed account repository.

    Requires redis-py >= 5 with async support.
    """

    def __init__(self, redis: "Redis") -> None:
        self._r = redis

    # ------------------------------------------------------------------
    # Serialisation helpers
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Revision management
    # ------------------------------------------------------------------

    async def _bump_revision(self) -> int:
        return int(await self._r.incr(_KEY_REV))

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def initialize(self) -> None:
        await self._r.setnx(_KEY_REV, "0")

    async def get_revision(self) -> int:
        v = await self._r.get(_KEY_REV)
        return int(v) if v else 0

    async def runtime_snapshot(self) -> RuntimeSnapshot:
        rev = await self.get_revision()
        # Scan all record keys.
        keys: list[str] = []
        async for k in self._r.scan_iter("accounts:record:*"):
            keys.append(k.decode() if isinstance(k, bytes) else k)

        items: list[AccountRecord] = []
        for key in keys:
            token = key.split(":", 2)[-1]
            h = await self._r.hgetall(key)
            if not h:
                continue
            record = hash_to_record(token, h)
            if not record.is_deleted():
                items.append(record)
        return RuntimeSnapshot(revision=rev, items=items)

    async def scan_changes(
        self,
        since_revision: int,
        *,
        limit: int = 5000,
    ) -> AccountChangeSet:
        rev = await self.get_revision()
        # Tokens whose revision > since_revision; 带分数以便提取本批最大 revision。
        entries = await self._r.zrangebyscore(
            _KEY_REV_LOG,
            since_revision + 1,
            "+inf",
            withscores=True,
            start=0,
            num=limit,
        )
        tokens: list[tuple[str, int]] = []
        batch_max_rev = 0
        for entry in entries:
            tok, score = entry
            tok_s = tok.decode() if isinstance(tok, bytes) else tok
            score_i = int(score)
            if score_i > batch_max_rev:
                batch_max_rev = score_i
            tokens.append((tok_s, score_i))
        items: list[AccountRecord] = []
        deleted: list[str] = []
        for token, _score in tokens:
            h = await self._r.hgetall(_record_key(token))
            if not h:
                deleted.append(token)
                continue
            record = hash_to_record(token, h)
            if record.is_deleted():
                deleted.append(token)
            else:
                items.append(record)
        return AccountChangeSet(
            revision=rev,
            batch_max_revision=batch_max_rev,
            items=items,
            deleted_tokens=deleted,
            has_more=len(entries) == limit,
        )

    async def upsert_accounts(
        self,
        items: list[AccountUpsert],
    ) -> AccountMutationResult:
        if not items:
            return AccountMutationResult()
        rev = await self._bump_revision()
        count = 0
        for item in items:
            try:
                token = AccountRecord.model_validate({"token": item.token, "pool": item.pool}).token
            except ValueError:
                continue
            pool = item.pool if item.pool in ("basic", "super", "heavy") else "basic"
            qs   = default_quota_set(pool)
            ts   = now_ms()
            record = AccountRecord(
                token    = token,
                pool     = pool,
                tags     = item.tags,
                ext      = item.ext,
                quota    = qs.to_dict(),
                created_at = ts,
                updated_at = ts,
            )
            key = _record_key(token)
            await self._r.hset(key, mapping=record_to_hash(record, rev))
            await self._r.sadd(_pool_key(pool), token)
            await self._r.zadd(_KEY_REV_LOG, {token: rev})
            count += 1
        return AccountMutationResult(upserted=count, revision=rev)

    async def patch_accounts(
        self,
        patches: list[AccountPatch],
    ) -> AccountMutationResult:
        if not patches:
            return AccountMutationResult()
        rev = await self._bump_revision()
        count = 0
        ts = now_ms()
        for patch in patches:
            key = _record_key(patch.token)
            h = await self._r.hgetall(key)
            if not h:
                continue
            record = hash_to_record(patch.token, h)

            updates: dict[str, str] = {
                "updated_at": str(ts),
                "revision":   str(rev),
            }
            if patch.status is not None:
                updates["status"] = patch.status.value
            if patch.state_reason is not None:
                updates["state_reason"] = patch.state_reason
            if patch.last_use_at is not None:
                updates["last_use_at"] = str(patch.last_use_at)
            if patch.last_fail_at is not None:
                updates["last_fail_at"] = str(patch.last_fail_at)
            if patch.last_fail_reason is not None:
                updates["last_fail_reason"] = patch.last_fail_reason
            if patch.last_sync_at is not None:
                updates["last_sync_at"] = str(patch.last_sync_at)
            if patch.last_clear_at is not None:
                updates["last_clear_at"] = str(patch.last_clear_at)
            if patch.pool is not None:
                updates["pool"] = patch.pool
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

            # Usage counters.
            if patch.usage_use_delta is not None:
                updates["usage_use_count"] = str(max(0, record.usage_use_count + patch.usage_use_delta))
            if patch.usage_fail_delta is not None:
                updates["usage_fail_count"] = str(max(0, record.usage_fail_count + patch.usage_fail_delta))
            if patch.usage_sync_delta is not None:
                updates["usage_sync_count"] = str(max(0, record.usage_sync_count + patch.usage_sync_delta))

            # Tags.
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

            # ext.
            ext = dict(record.ext)
            if patch.ext_merge:
                ext.update(patch.ext_merge)
            if patch.clear_failures:
                for k in ("cooldown_until", "cooldown_reason", "disabled_at",
                          "disabled_reason", "expired_at", "expired_reason",
                          "forbidden_strikes", "console_429_count"):
                    ext.pop(k, None)
                updates["status"]           = AccountStatus.ACTIVE.value
                updates["usage_fail_count"] = "0"
                updates["last_fail_at"]     = ""
                updates["last_fail_reason"] = ""
                updates["state_reason"]     = ""
            updates["ext"] = json.dumps(ext)

            await self._r.hset(key, mapping=updates)
            await self._r.zadd(_KEY_REV_LOG, {patch.token: rev})
            count += 1
        return AccountMutationResult(patched=count, revision=rev)

    async def delete_accounts(
        self,
        tokens: list[str],
    ) -> AccountMutationResult:
        if not tokens:
            return AccountMutationResult()
        rev = await self._bump_revision()
        ts  = now_ms()
        count = 0
        for token in tokens:
            key = _record_key(token)
            exists = await self._r.hget(key, "deleted_at")
            if exists and exists not in (b"", b"None", None):
                continue  # Already deleted.
            h = await self._r.hgetall(key)
            if not h:
                continue
            pool = (h.get(b"pool") or h.get("pool") or b"basic")
            if isinstance(pool, bytes):
                pool = pool.decode()
            await self._r.hset(key, mapping={
                "deleted_at": str(ts),
                "updated_at": str(ts),
                "revision":   str(rev),
            })
            await self._r.srem(_pool_key(pool), token)
            await self._r.zadd(_KEY_REV_LOG, {token: rev})
            count += 1
        return AccountMutationResult(deleted=count, revision=rev)

    async def get_accounts(
        self,
        tokens: list[str],
    ) -> list[AccountRecord]:
        if not tokens:
            return []
        results: list[AccountRecord] = []
        # Pipeline keeps batch maintenance from doing one network round trip per token.
        async with self._r.pipeline() as pipe:
            for token in tokens:
                pipe.hgetall(_record_key(token))
            hashes = await pipe.execute()
        for token, h in zip(tokens, hashes, strict=True):
            if h:
                results.append(hash_to_record(token, h))
        return results

    async def list_accounts(
        self,
        query: ListAccountsQuery,
    ) -> AccountPage:
        # Full scan — Redis is not optimised for filtered listing.
        all_records: list[AccountRecord] = []
        async for key in self._r.scan_iter("accounts:record:*"):
            token = (key.decode() if isinstance(key, bytes) else key).split(":", 2)[-1]
            h = await self._r.hgetall(key)
            if not h:
                continue
            r = hash_to_record(token, h)
            if not query.include_deleted and r.is_deleted():
                continue
            if query.pool and r.pool != query.pool:
                continue
            if query.status and r.status != query.status:
                continue
            all_records.append(r)

        # Sort.
        sort_key = query.sort_by
        all_records.sort(
            key=lambda r: getattr(r, sort_key, 0) or 0,
            reverse=query.sort_desc,
        )
        total = len(all_records)
        start = (query.page - 1) * query.page_size
        items = all_records[start : start + query.page_size]
        total_pages = max(1, (total + query.page_size - 1) // query.page_size)
        rev = await self.get_revision()
        return AccountPage(
            items=items,
            total=total,
            page=query.page,
            page_size=query.page_size,
            total_pages=total_pages,
            revision=rev,
        )

    async def replace_pool(
        self,
        command: BulkReplacePoolCommand,
    ) -> AccountMutationResult:
        existing = await self._r.smembers(_pool_key(command.pool))
        tokens = [
            (t.decode() if isinstance(t, bytes) else t) for t in existing
        ]
        deleted_result = await self.delete_accounts(tokens)
        upserted_result = await self.upsert_accounts(command.upserts)
        return AccountMutationResult(
            upserted=upserted_result.upserted,
            deleted=deleted_result.deleted,
            revision=upserted_result.revision,
        )

    async def reset_expired_console_windows(self) -> int:
        """Reset stale console windows to defaults (Redis has no SQL).

        The predicate comes from :mod:`._console_rules` — the same definition
        the SQL backends render into their WHERE clause.
        """
        now = now_ms()
        reset_json = json.dumps(console_reset_payload(now))

        to_reset: list[str] = []
        async for key in self._r.scan_iter("accounts:record:*"):
            key_s = key.decode() if isinstance(key, bytes) else key
            h = await self._r.hgetall(key_s)
            if not h:
                continue
            if hash_field(h, "status") != AccountStatus.ACTIVE.value:
                continue
            if hash_field(h, "deleted_at"):
                continue
            quota_raw = hash_field(h, "quota_console")
            try:
                quota = json.loads(quota_raw) if quota_raw else {}
            except (ValueError, TypeError):
                continue
            if is_console_window_expired(quota, now):
                to_reset.append(key_s.split(":", 2)[-1])

        if not to_reset:
            return 0

        rev = await self._bump_revision()
        for token in to_reset:
            await self._r.hset(_record_key(token), mapping={
                "quota_console": reset_json,
                "revision": str(rev),
                "updated_at": str(now),
            })
            await self._r.zadd(_KEY_REV_LOG, {token: rev})
        return len(to_reset)

    async def recover_console_expired_accounts(self) -> int:
        """Auto-recover console 429 EXPIRED accounts with successful history.

        Conditions live in :mod:`._console_rules` (single source of truth).
        """
        now = now_ms()

        to_recover: list[tuple[str, dict]] = []
        async for key in self._r.scan_iter("accounts:record:*"):
            key_s = key.decode() if isinstance(key, bytes) else key
            h = await self._r.hgetall(key_s)
            if not h:
                continue
            ext_raw = hash_field(h, "ext")
            try:
                ext = json.loads(ext_raw) if ext_raw else {}
            except (ValueError, TypeError):
                ext = {}
            if not should_recover_console_account(
                status=hash_field(h, "status"),
                deleted_at=hash_field(h, "deleted_at"),
                state_reason=hash_field(h, "state_reason"),
                use_count=hash_field(h, "usage_use_count"),
                ext=ext,
                now=now,
            ):
                continue
            token = key_s.split(":", 2)[-1]
            to_recover.append((token, strip_expired_marks(ext)))

        if not to_recover:
            return 0

        rev = await self._bump_revision()
        for token, ext in to_recover:
            await self._r.hset(_record_key(token), mapping={
                "status": "active",
                "state_reason": "",
                "ext": json.dumps(ext),
                "revision": str(rev),
                "updated_at": str(now),
            })
            await self._r.zadd(_KEY_REV_LOG, {token: rev})
        return len(to_recover)

    async def close(self) -> None:
        """Close the underlying Redis connection pool."""
        await self._r.aclose()


__all__ = ["RedisAccountRepository"]
