"""ProxyDirectory clearance-bundle lifecycle (build / refresh / warm)."""

import asyncio
from app.platform.logging.logger import logger
from app.platform.runtime.clock import now_ms
from .models import (
    ClearanceMode,
    ClearanceBundleState,
    ClearanceBundle,
)

from .clash_view import BundleKey, _clearance_host, _DEFAULT_CLEARANCE_ORIGIN


class _ClearanceMixin:
    async def _get_or_build_bundle(
        self,
        *,
        affinity_key: str,
        proxy_url: str,
        clearance_origin: str,
    ) -> ClearanceBundle | None:
        if self._clearance_mode == ClearanceMode.NONE:
            return None
        clearance_host = _clearance_host(clearance_origin)
        key: BundleKey = (affinity_key, clearance_host)

        async with self._lock:
            bundle = self._bundles.get(key)
            if bundle and bundle.state == ClearanceBundleState.VALID:
                return bundle
            if self._clearance_mode == ClearanceMode.ON_DEMAND and bundle is None:
                # Do not block the first request on FlareSolverr. A challenge
                # feedback creates an INVALID marker, which enables the next
                # acquire to perform the first solve on demand.
                return None
            task = self._refresh_tasks.get(key)
            if task is None or task.done():
                task = asyncio.create_task(
                    self._refresh_bundle(
                        key=key,
                        affinity_key=affinity_key,
                        proxy_url=proxy_url,
                        clearance_host=clearance_host,
                        clearance_origin=clearance_origin,
                    ),
                    name=f"clearance-refresh:{affinity_key}:{clearance_host}",
                )
                self._refresh_tasks[key] = task

        try:
            return await asyncio.shield(task)
        finally:
            if task.done():
                async with self._lock:
                    if self._refresh_tasks.get(key) is task:
                        self._refresh_tasks.pop(key, None)

    async def _refresh_bundle(
        self,
        *,
        key: BundleKey,
        affinity_key: str,
        proxy_url: str,
        clearance_host: str,
        clearance_origin: str,
    ) -> ClearanceBundle | None:
        if self._clearance_mode == ClearanceMode.MANUAL:
            bundle = self._manual.build_bundle(
                affinity_key=affinity_key,
                clearance_host=clearance_host,
            )
        elif self._clearance_mode in {
            ClearanceMode.FLARESOLVERR,
            ClearanceMode.ON_DEMAND,
        }:
            bundle = await self._flare.refresh_bundle(
                affinity_key=affinity_key,
                proxy_url=proxy_url,
                target_url=clearance_origin,
            )
        else:
            bundle = None

        if bundle:
            bundle = bundle.model_copy(update={"last_refresh_at": now_ms()})
            async with self._lock:
                self._bundles[key] = bundle
        return bundle

    async def invalidate_clearance(self) -> None:
        """Mark all cached clearance bundles as invalid.

        The next ``acquire()`` call for each affinity key will trigger a fresh
        FlareSolverr fetch (serialised by the single-flight guard).
        """
        async with self._lock:
            self._bundles = {
                k: b.model_copy(update={"state": ClearanceBundleState.INVALID})
                for k, b in self._bundles.items()
            }
        logger.debug("clearance bundles invalidated: count={}", len(self._bundles))

    async def warm_up(self) -> None:
        """Pre-fetch clearance bundles for all configured affinity keys.

        Called once at startup so the first real request does not have to wait
        for FlareSolverr.  Does NOT invalidate existing bundles first.
        """
        if self._clearance_mode in {
            ClearanceMode.NONE,
            ClearanceMode.ON_DEMAND,
        }:
            return
        async with self._lock:
            nodes = list(self._nodes)
        affinity_keys = (
            [(n.proxy_url or "direct", n.proxy_url or "") for n in nodes]
            if nodes
            else [("direct", "")]
        )
        for affinity, proxy_url in affinity_keys:
            await self._get_or_build_bundle(
                affinity_key=affinity,
                proxy_url=proxy_url,
                clearance_origin=_DEFAULT_CLEARANCE_ORIGIN,
            )

    async def refresh_clearance_safe(self) -> None:
        """Scheduled clearance refresh: build new bundles then swap atomically.

        Unlike ``invalidate_clearance() + warm_up()``, this never discards a
        working bundle before a replacement is ready.  If FlareSolverr is
        temporarily unavailable the old bundle remains valid and continues to
        serve requests.
        """
        if self._clearance_mode != ClearanceMode.FLARESOLVERR:
            return
        async with self._lock:
            nodes = list(self._nodes)
            existing = list(self._bundles.keys())

        refresh_targets: dict[BundleKey, tuple[str, str]] = {}
        default_items = (
            [(n.proxy_url or "direct", n.proxy_url or "") for n in nodes]
            if nodes
            else [("direct", "")]
        )
        for affinity, proxy_url in default_items:
            key: BundleKey = (affinity, _clearance_host(_DEFAULT_CLEARANCE_ORIGIN))
            refresh_targets[key] = (proxy_url, _DEFAULT_CLEARANCE_ORIGIN)
        for key in existing:
            affinity, clearance_host = key
            refresh_targets.setdefault(
                key,
                ("" if affinity == "direct" else affinity, f"https://{clearance_host}"),
            )

        for key, (proxy_url, clearance_origin) in refresh_targets.items():
            affinity, clearance_host = key
            if self._clearance_mode == ClearanceMode.MANUAL:
                new_bundle = self._manual.build_bundle(
                    affinity_key=affinity,
                    clearance_host=clearance_host,
                )
            else:
                new_bundle = await self._flare.refresh_bundle(
                    affinity_key=affinity,
                    proxy_url=proxy_url,
                    target_url=clearance_origin,
                )
            if new_bundle:
                async with self._lock:
                    self._bundles[key] = new_bundle
                logger.debug("clearance bundle refreshed: bundle={}", key)
            else:
                logger.warning(
                    "clearance refresh failed, keeping old bundle: bundle={}",
                    key,
                )
