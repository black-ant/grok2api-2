"""Account refresh service — quota fetch, apply and failure bookkeeping.

Phase implementations live in ``_refresh_fetch`` / ``_refresh_apply`` /
``_refresh_failure``; this module owns the public orchestration surface.
"""

import asyncio
from typing import TYPE_CHECKING
from app.platform.errors import UpstreamError
from app.platform.config.snapshot import get_config
from app.platform.logging.logger import logger
from app.platform.runtime.clock import now_ms
from app.platform.runtime.batch import run_batch
from .quota_defaults import (
    IMAGINE_QUOTA_MODE_IDS,
)
from .state_machine import is_manageable

if TYPE_CHECKING:
    from .repository import AccountRepository

from ._refresh_common import (
    RefreshResult,
)
from ._refresh_apply import _ApplyMixin
from ._refresh_fetch import _FetchMixin
from ._refresh_failure import _FailureMixin


class AccountRefreshService(_FetchMixin, _ApplyMixin, _FailureMixin):
    """Fetches real quota data from the upstream usage API and persists it.
    
    Triggers:
      1. Import   — fetch all modes supported by the account's pool.
      2. Call     — fetch the called mode only (async, non-blocking).
      3. Schedule — refresh one pool per loop using that pool's supported modes."""

    def __init__(self, repository: "AccountRepository") -> None:
        self._repo = repository
        self._lock = asyncio.Lock()
        self._od_lock = asyncio.Lock()
        self._od_last = 0.0

    async def refresh_on_import(self, tokens: list[str]) -> RefreshResult:
        """Called after bulk import — sync real quotas for all accounts."""
        records = await self._repo.get_accounts(tokens)
        active = [r for r in records if is_manageable(r)]
        if not active:
            return RefreshResult(checked=len(records))

        concurrency = get_config("account.refresh.usage_concurrency", 15)
        results = await run_batch(
            active,
            lambda r: self._refresh_one(r, apply_fallback=True, bootstrap=True),
            concurrency=concurrency,
        )
        agg = RefreshResult(checked=len(records))
        for r in results:
            agg.merge(r)
        return agg

    async def refresh_call_async(self, token: str, mode_id: int) -> None:
        """Fire-and-forget single-mode quota sync after a successful call."""
        record = (await self._repo.get_accounts([token]) or [None])[0]
        if record is None or record.is_deleted():
            return

        if mode_id in IMAGINE_QUOTA_MODE_IDS:
            try:
                windows = await self._fetch_imagine_quota(token)
            except UpstreamError as exc:
                if await self._expire_invalid_credentials(record, exc):
                    return
                raise
            if windows:
                await self._apply_image_quota_group(
                    record,
                    windows,
                    is_use=True,
                    use_at_ms=now_ms(),
                )
            else:
                await self._apply_image_quota_fallback(
                    record,
                    mode_id,
                    is_use=True,
                    use_at_ms=now_ms(),
                )
            return

        # mode_id=5 (CONSOLE) 是本地管理的配额，不需要请求 xai usage API
        # 直接做本地扣减并更新 usage_use_count
        if mode_id == 5:
            await self._apply_single_mode(
                record, mode_id, window=None, is_use=True, use_at_ms=now_ms()
            )
            return

        try:
            window = await self._fetch_mode_quota(token, record.pool, mode_id)
        except UpstreamError as exc:
            if await self._expire_invalid_credentials(record, exc):
                return
            raise
        await self._apply_single_mode(
            record, mode_id, window, is_use=True, use_at_ms=now_ms()
        )

    async def refresh_scheduled(self, pool: str | None = None) -> RefreshResult:
        """Periodic refresh — fetch real quotas for all (or one pool's) accounts.

        Args:
            pool: When set, only refreshes accounts belonging to that pool.
                  When ``None``, refreshes all pools.
        """
        snapshot = await self._repo.runtime_snapshot()
        records = [r for r in snapshot.items if is_manageable(r)]
        if pool is not None:
            records = [r for r in records if r.pool == pool]

        concurrency = get_config("account.refresh.usage_concurrency", 15)
        results = await run_batch(
            records,
            lambda r: self._refresh_one(r, apply_fallback=True),
            concurrency=concurrency,
        )
        agg = RefreshResult()
        for r in results:
            agg.merge(r)
        return agg

    async def refresh_on_demand(self) -> RefreshResult:
        """Throttled on-demand refresh triggered by request path."""
        min_interval = float(
            get_config("account.refresh.on_demand_min_interval_sec", 300)
        )
        import time

        now = time.monotonic()
        if now - self._od_last < min_interval:
            return RefreshResult()
        if self._od_lock.locked():
            return RefreshResult()
        async with self._od_lock:
            now = time.monotonic()
            if now - self._od_last < min_interval:
                return RefreshResult()
            result = await self.refresh_scheduled()
            self._od_last = time.monotonic()
            return result

    async def refresh_tokens(self, tokens: list[str]) -> RefreshResult:
        """Explicit refresh for a list of tokens (admin / manual trigger)."""
        records = [r for r in await self._repo.get_accounts(tokens) if is_manageable(r)]
        concurrency = get_config("account.refresh.usage_concurrency", 15)
        results = await run_batch(
            records,
            lambda r: self._refresh_one(r, bootstrap=True),
            concurrency=concurrency,
        )
        agg = RefreshResult()
        for r in results:
            agg.merge(r)
        return agg

    async def reset_expired_console_windows(self) -> int:
        """批量重置过期/卡死的 console 配额（委托给存储后端的 SQL 优化）。

        Returns:
            重置的账号数量。
        """
        count = await self._repo.reset_expired_console_windows()
        if count > 0:
            logger.debug("console quota windows auto-reset: count={}", count)
        return count

    async def recover_console_expired_accounts(self) -> int:
        """自动恢复 console 429 EXPIRED 账号（满足条件）。

        恢复条件（AND）：
        - status = EXPIRED
        - state_reason = console_429_threshold_exceeded
        - usage_use_count > 5（有成功调用历史）
        - expired_at <= now - 1 小时（等待时间够了）

        恢复操作：
        - status: EXPIRED → ACTIVE
        - 清理 ext 中的 expired_at / expired_reason / console_429_count / console_429_last_at

        Returns:
            恢复的账号数量。
        """
        count = await self._repo.recover_console_expired_accounts()
        if count > 0:
            logger.info("console expired accounts auto-recovered: count={}", count)
        return count


__all__ = ['AccountRefreshService', 'RefreshResult']
