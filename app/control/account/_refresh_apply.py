"""Refresh service phase: _ApplyMixin."""

from app.platform.errors import UpstreamError
from app.platform.logging.logger import logger
from app.platform.runtime.clock import now_ms
from app.control.model.enums import ALL_MODES_FULL
from .enums import AccountStatus, QuotaSource
from .models import AccountRecord, QuotaWindow
from .quota_defaults import (
    default_quota_window,
    image_quota_window,
    normalize_quota_window,
)

from ._refresh_common import RefreshResult, _IMAGE_EXT_MODE_KEYS, _MODE_KEYS, _image_quota_ext_patch, _infer_pool_from_live_windows


class _ApplyMixin:
    async def _refresh_one(
        self,
        record: AccountRecord,
        *,
        apply_fallback: bool = False,
        bootstrap: bool = False,
    ) -> RefreshResult:
        """Fetch all pool-supported modes from the usage API and persist them.

        apply_fallback=True  — used by scheduled/import paths: when API fails,
                               decrement REAL quotas or reset expired DEFAULT windows.
        apply_fallback=False — used by manual/on-demand paths: if API fails, return
                               failed=1 immediately without touching stored data.
        """
        if record.is_deleted():
            return RefreshResult()

        try:
            windows = await self._fetch_all_quotas(
                record.token, record.pool, bootstrap=bootstrap
            )
        except UpstreamError as exc:
            if await self._expire_invalid_credentials(record, exc):
                return RefreshResult(checked=1, expired=1, failed=0)
            raise

        # API call completely failed — no real data available.
        if windows is None:
            if not apply_fallback:
                return RefreshResult(checked=1, failed=1)
            # Scheduled/import path: apply conservative fallback.
            return await self._apply_fallback(record)

        # We got at least a response — apply real data per mode.
        qs = record.quota_set()
        now = now_ms()
        patches: dict[str, dict] = {}
        refreshed = False
        inferred = _infer_pool_from_live_windows(windows)
        effective_pool = inferred if (bootstrap and inferred) else record.pool

        for mode in ALL_MODES_FULL:
            mode_id = int(mode)
            if mode_id in windows:
                window = normalize_quota_window(
                    effective_pool, mode_id, windows[mode_id]
                )
                if window is None:
                    continue
                patches[_MODE_KEYS[mode_id]] = window.to_dict()
                refreshed = True
            elif apply_fallback:
                existing = qs.get(mode_id)
                if existing is None:
                    continue
                if existing.source == QuotaSource.REAL:
                    patches[_MODE_KEYS[mode_id]] = QuotaWindow(
                        remaining=max(0, existing.remaining - 1),
                        total=existing.total,
                        window_seconds=existing.window_seconds,
                        reset_at=existing.reset_at,
                        synced_at=existing.synced_at,
                        source=QuotaSource.ESTIMATED,
                    ).to_dict()
                elif existing.is_window_expired(now):
                    default = default_quota_window(effective_pool, mode_id)
                    if default is None:
                        continue
                    patches[_MODE_KEYS[mode_id]] = QuotaWindow(
                        remaining=default.total,
                        total=default.total,
                        window_seconds=default.window_seconds,
                        reset_at=now + default.window_seconds * 1000,
                        synced_at=now,
                        source=QuotaSource.DEFAULT,
                    ).to_dict()

        ext_patch = _image_quota_ext_patch(record, windows)
        if ext_patch:
            refreshed = True

        if not patches and not ext_patch:
            return RefreshResult(checked=1, failed=0 if refreshed else 1)

        # Infer pool type from live quota data and patch if it changed.
        pool_patch = inferred if inferred is not None and inferred != record.pool else None
        if pool_patch:
            logger.info(
                "account pool updated from live quota: token={}... previous_pool={} current_pool={}",
                record.token[:10],
                record.pool,
                inferred,
            )

        from .commands import AccountPatch

        await self._repo.patch_accounts(
            [
                AccountPatch(
                    token=record.token,
                    pool=pool_patch,
                    last_sync_at=now_ms() if refreshed else None,
                    usage_sync_delta=1 if refreshed else None,
                    ext_merge=ext_patch or None,
                    **patches,  # type: ignore[arg-type]
                )
            ]
        )
        was_cooling = record.status == AccountStatus.COOLING
        return RefreshResult(
            checked=1,
            refreshed=1 if refreshed else 0,
            failed=0 if refreshed else 1,
            recovered=1 if (was_cooling and refreshed) else 0,
        )

    async def _apply_fallback(self, record: AccountRecord) -> RefreshResult:
        """Conservative fallback when API is unreachable (scheduled/import path only)."""
        qs = record.quota_set()
        now = now_ms()
        patches: dict[str, dict] = {}

        for mode in ALL_MODES_FULL:
            mode_id = int(mode)
            existing = qs.get(mode_id)
            if existing is None:
                continue
            if existing.source == QuotaSource.REAL:
                patches[_MODE_KEYS[mode_id]] = QuotaWindow(
                    remaining=max(0, existing.remaining - 1),
                    total=existing.total,
                    window_seconds=existing.window_seconds,
                    reset_at=existing.reset_at,
                    synced_at=existing.synced_at,
                    source=QuotaSource.ESTIMATED,
                ).to_dict()
            elif existing.is_window_expired(now):
                default = default_quota_window(record.pool, mode_id)
                if default is None:
                    continue
                patches[_MODE_KEYS[mode_id]] = QuotaWindow(
                    remaining=default.total,
                    total=default.total,
                    window_seconds=default.window_seconds,
                    reset_at=now + default.window_seconds * 1000,
                    synced_at=now,
                    source=QuotaSource.DEFAULT,
                ).to_dict()

        if patches:
            from .commands import AccountPatch

            await self._repo.patch_accounts(
                [AccountPatch(token=record.token, **patches)]
            )  # type: ignore[arg-type]

        return RefreshResult(checked=1, failed=1)

    async def _apply_image_quota_group(
        self,
        record: AccountRecord,
        windows: dict[int, QuotaWindow],
        *,
        is_use: bool = False,
        use_at_ms: int | None = None,
    ) -> None:
        from .commands import AccountPatch

        ext_patch = _image_quota_ext_patch(record, windows)
        if not ext_patch and not is_use:
            return
        await self._repo.patch_accounts(
            [
                AccountPatch(
                    token=record.token,
                    ext_merge=ext_patch or None,
                    last_sync_at=now_ms() if ext_patch else None,
                    usage_sync_delta=1 if ext_patch else None,
                    usage_use_delta=1 if is_use else None,
                    last_use_at=use_at_ms if is_use else None,
                )
            ]
        )

    async def _apply_image_quota_fallback(
        self,
        record: AccountRecord,
        mode_id: int,
        *,
        is_use: bool = False,
        use_at_ms: int | None = None,
    ) -> None:
        from .commands import AccountPatch

        mode_key = _IMAGE_EXT_MODE_KEYS.get(mode_id)
        ext_patch: dict = {}
        if mode_key is not None:
            window = image_quota_window(record.ext, mode_key)
            if window.remaining >= 0:
                ext_patch = _image_quota_ext_patch(
                    record,
                    {
                        mode_id: QuotaWindow(
                            remaining=max(0, window.remaining - 1),
                            total=window.total,
                            window_seconds=window.window_seconds,
                            reset_at=window.reset_at,
                            synced_at=window.synced_at,
                            source=QuotaSource.ESTIMATED,
                        )
                    },
                )
        await self._repo.patch_accounts(
            [
                AccountPatch(
                    token=record.token,
                    ext_merge=ext_patch or None,
                    usage_use_delta=1 if is_use else None,
                    last_use_at=use_at_ms if is_use else None,
                )
            ]
        )

    async def _apply_single_mode(
        self,
        record: AccountRecord,
        mode_id: int,
        window: QuotaWindow | None,
        *,
        is_use: bool = False,
        use_at_ms: int | None = None,
    ) -> None:
        qs = record.quota_set()
        mode_key = _MODE_KEYS.get(mode_id)
        if mode_key is None:
            logger.warning(
                "account single-mode sync skipped: token={}... pool={} mode_id={} reason=unknown_mode",
                record.token[:10],
                record.pool,
                mode_id,
            )
            return

        quota_patch: dict[str, dict] = {}
        if window is not None:
            normalized = normalize_quota_window(record.pool, mode_id, window)
            if normalized is None:
                logger.debug(
                    "account single-mode quota patch skipped: token={}... pool={} mode_id={} reason=unsupported_mode",
                    record.token[:10],
                    record.pool,
                    mode_id,
                )
                return
            quota_patch[mode_key] = normalized.to_dict()
        else:
            existing = qs.get(mode_id)
            if existing is not None:
                now = now_ms()
                # 如果窗口已过期，重置为默认值（适用于本地管理的配额，如 console）
                if existing.is_window_expired(now):
                    default = default_quota_window(record.pool, mode_id)
                    if default is not None:
                        new_remaining = max(0, default.total - 1)  # 本次调用消耗1次
                        # console (mode_id=5) 阈值轮换策略：reset_at=None，
                        # 让后续扣减在 remaining<=12 时再启动计时器，与 else 分支一致；
                        # 非 console 模式保持原行为：首次使用即启动计时器
                        if mode_id == 5:
                            reset_at = None
                        else:
                            reset_at = now + default.window_seconds * 1000
                        quota_patch[mode_key] = QuotaWindow(
                            remaining=new_remaining,
                            total=default.total,
                            window_seconds=default.window_seconds,
                            reset_at=reset_at,
                            synced_at=now,
                            source=QuotaSource.DEFAULT,
                        ).to_dict()
                else:
                    # Console 配额轮换策略：remaining 降到阈值时才启动恢复计时器，
                    # 避免同一批账号被反复选中（评分机制会优先选配额充足的账号）。
                    new_remaining = max(0, existing.remaining - 1)
                    reset_at = existing.reset_at
                    if mode_id == 5:
                        # console 配额：remaining <= 12 时才启动恢复计时器
                        if reset_at is None and new_remaining <= 12 and existing.window_seconds > 0:
                            reset_at = now + existing.window_seconds * 1000
                    else:
                        # 非 console 模式保持原有逻辑：首次使用即启动计时器
                        if reset_at is None and existing.window_seconds > 0:
                            reset_at = now + existing.window_seconds * 1000
                    quota_patch[mode_key] = QuotaWindow(
                        remaining=new_remaining,
                        total=existing.total,
                        window_seconds=existing.window_seconds,
                        reset_at=reset_at,
                        synced_at=existing.synced_at,
                        source=QuotaSource.ESTIMATED,
                    ).to_dict()
            else:
                logger.debug(
                    "account single-mode quota patch skipped: token={}... pool={} mode_id={} reason=unsupported_mode",
                    record.token[:10],
                    record.pool,
                    mode_id,
                )

        from .commands import AccountPatch

        await self._repo.patch_accounts(
            [
                AccountPatch(
                    token=record.token,
                    last_sync_at=now_ms() if window is not None else None,
                    usage_sync_delta=1 if window is not None else None,
                    usage_use_delta=1 if is_use else None,
                    last_use_at=use_at_ms if is_use else None,
                    **quota_patch,  # type: ignore[arg-type]
                )
            ]
        )

    async def _expire_invalid_credentials(
        self, record: AccountRecord, exc: UpstreamError
    ) -> bool:
        from .invalid_credentials import mark_account_invalid_credentials

        return await mark_account_invalid_credentials(
            self._repo,
            record.token,
            exc,
            source="usage refresh",
        )
