"""Background loops owned by the application lifespan.

Each loop is crash-tolerant: unexpected exceptions are logged at debug level
and the loop keeps running, because these tasks must outlive transient DB or
upstream failures. ``CancelledError`` always propagates so shutdown is prompt.
"""

import asyncio
from typing import Any

from app.platform.logging.logger import logger


async def directory_sync_loop(
    directory: Any,
    *,
    idle_interval: int,
    active_interval: int,
    idle_after: int = 5,
) -> None:
    """Keep the in-memory account table in sync with the repository.

    Polls quickly (``active_interval``) for a few rounds after detecting a
    change, then backs off to ``idle_interval`` so bulk imports are picked up
    promptly without paying a fast poll forever.
    """
    idle_streak = 0
    while True:
        interval = active_interval if idle_streak < idle_after else idle_interval
        await asyncio.sleep(interval)
        try:
            changed = await directory.sync_if_changed()
            idle_streak = 0 if changed else min(idle_streak + 1, idle_after)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("account directory sync error: error={}", exc)
            idle_streak = idle_after  # back off on errors


async def console_reset_loop(refresh_service: Any, *, interval: int = 30) -> None:
    """Reset expired console quota windows on a fixed cadence."""
    while True:
        await asyncio.sleep(interval)
        try:
            await refresh_service.reset_expired_console_windows()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("console quota reset loop error: error={}", exc)


async def console_recovery_loop(refresh_service: Any, *, interval: int = 600) -> None:
    """Recover console 429 EXPIRED accounts that qualify for restoration."""
    while True:
        await asyncio.sleep(interval)
        try:
            await refresh_service.recover_console_expired_accounts()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("console expired recovery loop error: error={}", exc)


def deleted_cleanup_settings(config: Any) -> dict[str, object]:
    """Read deleted-account retention settings from the config snapshot."""
    return {
        "retention_days": max(
            0,
            config.get_int("account.cleanup.deleted_retention_days", 7),
        ),
        "run_at": config.get_str("account.cleanup.run_at", "03:30"),
        "batch_size": max(1, config.get_int("account.cleanup.batch_size", 5000)),
        "vacuum": config.get_bool("account.cleanup.vacuum", False),
    }


async def cancel_tasks(*tasks: asyncio.Task | None) -> None:
    """Cancel and await the given tasks, ignoring ``None`` entries."""
    for task in tasks:
        if task is None:
            continue
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


__all__ = [
    "cancel_tasks",
    "console_recovery_loop",
    "console_reset_loop",
    "deleted_cleanup_settings",
    "directory_sync_loop",
]
