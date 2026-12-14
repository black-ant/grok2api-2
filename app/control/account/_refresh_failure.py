"""Refresh service phase: _FailureMixin."""

from app.platform.logging.logger import logger
from app.platform.runtime.clock import now_ms
from .enums import AccountStatus, QuotaSource
from .models import QuotaWindow
from .quota_defaults import (
    IMAGINE_QUOTA_MODE_IDS,
    image_quota_window,
)

from ._refresh_common import _IMAGE_EXT_MODE_KEYS, _MODE_KEYS, _image_quota_ext_patch


class _FailureMixin:
    async def record_failure_async(
        self, token: str, mode_id: int, exc: BaseException | None = None
    ) -> None:
        """Fire-and-forget: persist failure counter and timestamp after a failed call."""
        from .commands import AccountPatch

        try:
            if exc is not None:
                record = next(iter(await self._repo.get_accounts([token])), None)
                if record is not None and await self._expire_invalid_credentials(
                    record, exc
                ):
                    return
                from app.dataplane.reverse.protocol.xai_usage import (
                    is_content_refusal_error,
                )

                if is_content_refusal_error(exc):
                    # The account worked; only the request content was refused.
                    return
                if (
                    record is not None
                    and getattr(exc, 'status', None) == 429
                    and mode_id in IMAGINE_QUOTA_MODE_IDS
                ):
                    now = now_ms()
                    mode_key = _IMAGE_EXT_MODE_KEYS[mode_id]
                    window = image_quota_window(record.ext, mode_key)
                    reset_at = window.reset_at
                    if reset_at is None:
                        reset_at = now + max(window.window_seconds, 1) * 1000
                    image_window = QuotaWindow(
                        remaining=0,
                        total=window.total,
                        window_seconds=window.window_seconds,
                        reset_at=reset_at,
                        synced_at=window.synced_at,
                        source=QuotaSource.ESTIMATED,
                    )
                    await self._repo.patch_accounts(
                        [
                            AccountPatch(
                                token=token,
                                usage_fail_delta=1,
                                last_fail_at=now,
                                last_fail_reason='rate_limited',
                                ext_merge=_image_quota_ext_patch(
                                    record, {mode_id: image_window}
                                ),
                            )
                        ]
                    )
                    return
                if (
                    record is not None
                    and getattr(exc, "status", None) == 429
                    and mode_id in _MODE_KEYS
                ):
                    now = now_ms()
                    quota_patch: dict[str, dict] = {}
                    window = record.quota_set().get(mode_id)
                    extra_patch: dict = {}
                    if window is not None:
                        if mode_id == 5:
                            # Console 429: 一次直接清零（扣 20），账号当前窗口不再可用
                            # 立即启动恢复计时器，窗口结束后由巡检任务重置
                            new_remaining = 0
                            reset_at = window.reset_at
                            if reset_at is None and window.window_seconds > 0:
                                reset_at = now + window.window_seconds * 1000
                            quota_patch[_MODE_KEYS[mode_id]] = QuotaWindow(
                                remaining=new_remaining,
                                total=window.total,
                                window_seconds=window.window_seconds,
                                reset_at=reset_at,
                                synced_at=window.synced_at,
                                source=QuotaSource.ESTIMATED,
                            ).to_dict()
                            # Console 专属 429 计数器（独立于 usage_fail_count，
                            # 避免被 500/网络超时等其他失败干扰）。
                            # 12 小时滑动窗口：距离上次 429 超过 12 小时 → 计数重置为 0
                            ext_data = record.ext or {}
                            last_429_at = int(ext_data.get("console_429_last_at", 0))
                            sliding_window_ms = 12 * 3600 * 1000
                            if last_429_at > 0 and (now - last_429_at) > sliding_window_ms:
                                console_429_count = 0
                            else:
                                console_429_count = int(ext_data.get("console_429_count", 0))
                            new_429_count = console_429_count + 1
                            ext_merge: dict = {
                                **ext_data,
                                "console_429_count": new_429_count,
                                "console_429_last_at": now,
                            }
                            # 12 小时内累计 3 次 429 标记为 EXPIRED 异常组
                            if new_429_count >= 3:
                                extra_patch["status"] = AccountStatus.EXPIRED
                                extra_patch["state_reason"] = "console_429_threshold_exceeded"
                                ext_merge["expired_at"] = now
                                ext_merge["expired_reason"] = "console_429_threshold_exceeded"
                                logger.info(
                                    "account marked expired due to repeated 429: token={}... count={}",
                                    token[:10],
                                    new_429_count,
                                )
                            extra_patch["ext_merge"] = ext_merge
                        else:
                            # 非 console 模式保持原有清零逻辑
                            reset_at = (
                                window.reset_at
                                if window.reset_at is not None and window.reset_at > now
                                else now + max(window.window_seconds, 1) * 1000
                            )
                            quota_patch[_MODE_KEYS[mode_id]] = QuotaWindow(
                                remaining=0,
                                total=window.total,
                                window_seconds=window.window_seconds,
                                reset_at=reset_at,
                                synced_at=window.synced_at,
                                source=QuotaSource.ESTIMATED,
                            ).to_dict()
                    await self._repo.patch_accounts(
                        [
                            AccountPatch(
                                token=token,
                                usage_fail_delta=1,
                                last_fail_at=now,
                                last_fail_reason="rate_limited",
                                **extra_patch,
                                **quota_patch,
                            )
                        ]
                    )
                    return
            await self._repo.patch_accounts(
                [
                    AccountPatch(
                        token=token,
                        usage_fail_delta=1,
                        last_fail_at=now_ms(),
                    )
                ]
            )
        except Exception as exc:
            logger.debug(
                "account failure record update failed: token={}... error={}",
                token[:10],
                exc,
            )
