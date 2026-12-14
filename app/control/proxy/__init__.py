"""Proxy directory — node pools, clearance bundles and lease accounting."""

import asyncio
from app.platform.logging.logger import logger
from app.platform.config.snapshot import get_config
from app.platform.runtime.clock import now_ms
from app.platform.runtime.ids import next_hex
from .models import (
    EgressMode,
    ClearanceMode,
    ClearanceBundleState,
    EgressNode,
    ClearanceBundle,
    ProxyLease,
    ProxyFeedback,
    ProxyFeedbackKind,
    RequestKind,
    ProxyScope,
)
from .providers.manual import ManualClearanceProvider
from .providers.flaresolverr import FlareSolverrClearanceProvider
from app.platform.request_logging import record_proxy_lease

from ._clearance import _ClearanceMixin
from ._directory_load import _LoadMixin
from .clash_view import BundleKey, _DEFAULT_CLEARANCE_ORIGIN, _clearance_host
from .bridge import get_proxy_bridge_manager
from .clash import find_clash_candidate
from .clash_view import _clash_egress_ip, _clash_mapping, _clash_speed_results

class ProxyDirectory(_LoadMixin, _ClearanceMixin):
    """Owns egress nodes and clearance bundles.

    Thread-safety: all mutations are protected by ``_lock``.
    """

    def __init__(self) -> None:

        self._nodes: list[EgressNode] = []

        self._resource_nodes: list[EgressNode] = []  # for media downloads

        self._bundles: dict[BundleKey, ClearanceBundle] = {}

        self._lock = asyncio.Lock()

        # Single-flight guard: at most one clearance provider call per

        # proxy+host key. Other coroutines await the same task result.

        self._refresh_tasks: dict[BundleKey, asyncio.Task[ClearanceBundle | None]] = {}

        self._manual = ManualClearanceProvider()

        self._flare = FlareSolverrClearanceProvider()

        self._egress_mode: EgressMode = EgressMode.DIRECT

        self._clearance_mode: ClearanceMode = ClearanceMode.NONE

        self._config_sig: tuple | None = None

        # Pool cursor for PROXY_POOL mode: sticky routing with failure-driven rotate.

        # Incremented on node failure; all callers see the same cursor under _lock.

        self._pool_cursor: int = 0
    async def acquire(

        self,

        *,

        scope: ProxyScope = ProxyScope.APP,

        kind: RequestKind = RequestKind.HTTP,

        resource: bool = False,

        clearance_origin: str | None = None,

        proxy_url_override: str | None = None,

    ) -> ProxyLease:

        """Return a ProxyLease for the next request.

        For DIRECT mode, returns a lease with no proxy or clearance.

        """

        proxy_override = proxy_url_override is not None

        proxy_url = (

            str(proxy_url_override).strip()

            if proxy_override

            else await self._pick_proxy_url(resource=resource)

        ) or None

        proxy_node = (

            None

            if proxy_override or not proxy_url

            else await self._find_node(proxy_url, resource)

        )

        affinity = proxy_url or "direct"

        clearance_host = _clearance_host(clearance_origin)

        bundle = await self._get_or_build_bundle(

            affinity_key=affinity,

            proxy_url=proxy_url or "",

            clearance_origin=clearance_origin or _DEFAULT_CLEARANCE_ORIGIN,

        )

        lease = ProxyLease(

            lease_id=next_hex(),

            proxy_url=proxy_url,

            proxy_override=proxy_override,

            proxy_id=proxy_node.proxy_id if proxy_node else None,

            proxy_name=proxy_node.proxy_name if proxy_node else '',

            proxy_type=proxy_node.proxy_type if proxy_node else '',

            proxy_server=proxy_node.proxy_server if proxy_node else '',

            proxy_port=proxy_node.proxy_port if proxy_node else None,

            proxy_kernel=proxy_node.proxy_kernel if proxy_node else '',

            egress_ip=proxy_node.egress_ip if proxy_node else '',

            cf_cookies=bundle.cf_cookies if bundle else "",

            user_agent=bundle.user_agent if bundle else "",

            clearance_host=clearance_host,

            scope=scope,

            kind=kind,

            acquired_at=now_ms(),

        )

        record_proxy_lease(lease)

        return lease
    async def feedback(self, lease: ProxyLease, result: ProxyFeedback) -> None:

        """Apply upstream feedback to the appropriate egress node."""

        if result.kind in (

            ProxyFeedbackKind.CHALLENGE,

            ProxyFeedbackKind.UNAUTHORIZED,

        ):

            # Invalidate associated clearance bundle.

            key = (lease.proxy_url or "direct", lease.clearance_host)

            async with self._lock:

                bundle = self._bundles.get(key)

                if bundle:

                    self._bundles[key] = bundle.model_copy(

                        update={"state": ClearanceBundleState.INVALID}

                    )

                elif self._clearance_mode != ClearanceMode.NONE:

                    # Keep a per-affinity marker so on-demand mode knows that

                    # the next acquire must solve instead of returning empty

                    # clearance again.

                    self._bundles[key] = ClearanceBundle(

                        bundle_id=f"invalid:{next_hex()}",

                        state=ClearanceBundleState.INVALID,

                        affinity_key=key[0],

                        clearance_host=key[1],

                    )

        # In PROXY_POOL mode, rotate to the next node on any failure so the

        # next acquire() prefers a different egress rather than hammering the

        # same broken node.

        if (

            self._egress_mode == EgressMode.PROXY_POOL

            and not lease.proxy_override

            and lease.proxy_url

            and result.kind

            in (

                ProxyFeedbackKind.CHALLENGE,

                ProxyFeedbackKind.UNAUTHORIZED,

                ProxyFeedbackKind.FORBIDDEN,

                ProxyFeedbackKind.TRANSPORT_ERROR,

            )

        ):

            async with self._lock:

                self._pool_cursor += 1

                logger.debug(

                    "proxy pool cursor advanced: proxy={} kind={} cursor={}",

                    lease.proxy_url,

                    result.kind,

                    self._pool_cursor,

                )
    async def _find_node(

        self,

        proxy_url: str,

        resource: bool,

    ) -> EgressNode | None:

        async with self._lock:

            nodes = (

                self._resource_nodes if resource and self._resource_nodes else self._nodes

            )

            return next((node for node in nodes if node.proxy_url == proxy_url), None)
    async def _pick_proxy_url(self, resource: bool = False) -> str | None:

        if self._egress_mode == EgressMode.DIRECT:

            return None

        async with self._lock:

            # Prefer resource-specific nodes when available; fall back to base nodes.

            nodes = (

                self._resource_nodes

                if resource and self._resource_nodes

                else self._nodes

            )

            if not nodes:

                return None

            if self._egress_mode == EgressMode.SINGLE_PROXY:

                return nodes[0].proxy_url

            # PROXY_POOL: sticky routing — use current cursor, rotate on failure.

            idx = self._pool_cursor % len(nodes)

            return nodes[idx].proxy_url
    @property

    def egress_mode(self) -> EgressMode:

        return self._egress_mode
    @property

    def clearance_mode(self) -> ClearanceMode:

        return self._clearance_mode
    @property

    def node_count(self) -> int:

        return len(self._nodes)
    @property

    def nodes(self) -> list[EgressNode]:

        """Read-only snapshot of the current egress node list."""

        return list(self._nodes)
    @property

    def bundles(self) -> dict[BundleKey, ClearanceBundle]:

        """Read-only snapshot of the current clearance bundles."""

        return dict(self._bundles)

_directory: ProxyDirectory | None = None

async def acquire_clash_proxy_lease(proxy_id: str) -> tuple[ProxyLease, str]:
    """Build a request-scoped lease for one configured Clash node."""
    cfg = get_config()
    raw_yaml = (
        cfg.get_str("proxy.clash.draft_yaml", "").strip()
        or cfg.get_str("proxy.clash.yaml", "").strip()
    )
    candidate = find_clash_candidate(raw_yaml, proxy_id)
    configured_kernels = _clash_mapping(cfg, "proxy.clash.pool_kernels")
    preferred_kernel = (
        "native"
        if candidate.kernels == ("native",)
        else configured_kernels.get(candidate.proxy_id)
    )
    bridge_manager = get_proxy_bridge_manager()
    selected_url, selected_kernel = await bridge_manager.ensure_candidate(
        candidate,
        preferred_kernel,
        auto_download=cfg.get_bool("proxy.kernels.auto_download", True),
    )
    directory = await get_proxy_directory()
    egress_ip = _clash_egress_ip(
        _clash_speed_results(cfg),
        candidate.proxy_id,
    )
    lease = await directory.acquire(proxy_url_override=selected_url)
    lease = lease.model_copy(
        update={
            'proxy_id': candidate.proxy_id,
            'proxy_name': candidate.name,
            'proxy_type': candidate.proxy_type,
            'proxy_server': candidate.server,
            'proxy_port': candidate.port,
            'proxy_kernel': selected_kernel,
            'egress_ip': egress_ip,
        }
    )
    record_proxy_lease(lease)
    return lease, selected_kernel

async def get_proxy_directory() -> ProxyDirectory:
    """Return the module-level ProxyDirectory, reloading config if it changed."""
    global _directory
    if _directory is None:
        _directory = ProxyDirectory()
    await _directory.load()
    return _directory

__all__ = [
    "ProxyDirectory",
    "acquire_clash_proxy_lease",
    "get_proxy_directory",
]

