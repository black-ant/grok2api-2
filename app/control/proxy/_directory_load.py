"""ProxyDirectory.load — full state load from the config snapshot."""

from typing import Any
from app.platform.logging.logger import logger
from app.platform.config.snapshot import get_config
from .config import normalize_legacy_http_proxy, resolve_clearance_config
from .models import (
    EgressMode,
    ClearanceMode,
    ClearanceBundleState,
    EgressNode,
)
from .bridge import KernelBridgeError, get_proxy_bridge_manager
from .clash import (
    ClashParseError,
    find_clash_candidate,
    parse_clash_yaml,
)

from .clash_view import (
    _clash_egress_ip,
    _clash_mapping,
    _clash_proxy_metadata,
    _clash_speed_results,
    _clash_speed_signature,
    _unique_proxy_ids,
)


class _LoadMixin:
    async def load(self) -> None:
        """Load proxy configuration from the current config snapshot."""
        cfg = get_config()
        clash_speed_results = _clash_speed_results(cfg)
        clash_proxy_metadata: dict[str, dict[str, Any]] = {}
        egress_mode = EgressMode(cfg.get_str("proxy.egress.mode", "direct"))
        clearance_mode = ClearanceMode.parse(
            cfg.get_str("proxy.clearance.mode", "none")
        )
        base_url = normalize_legacy_http_proxy(cfg.get_str("proxy.egress.proxy_url", ""))
        res_url = normalize_legacy_http_proxy(
            cfg.get_str("proxy.egress.resource_proxy_url", "")
        )
        base_pool = tuple(
            normalize_legacy_http_proxy(value)
            for value in cfg.get_list("proxy.egress.proxy_pool", [])
        )
        res_pool = tuple(
            normalize_legacy_http_proxy(value)
            for value in cfg.get_list("proxy.egress.resource_proxy_pool", [])
        )
        if hasattr(cfg, 'get_bool'):
            clash_enabled = cfg.get_bool('proxy.clash.enabled', False)
        else:
            clash_enabled = cfg.get_str('proxy.clash.enabled', '').strip().lower() in {
                '1', 'true', 'yes', 'on'
            }
        clash_yaml = cfg.get_str('proxy.clash.yaml', '')
        clash_proxy_id = cfg.get_str('proxy.clash.selected_proxy_id', '')
        clash_kernel = cfg.get_str('proxy.clash.selected_kernel', 'auto')
        clash_url = cfg.get_str('proxy.clash.selected_url', '')
        clash_pool_ids = _unique_proxy_ids(
            cfg.get_list('proxy.clash.pool_proxy_ids', [])
        )
        clash_pool_kernels = _clash_mapping(cfg, 'proxy.clash.pool_kernels')
        resolved_pool_kernels: dict[str, str] = {}
        if clash_enabled:
            if clash_yaml and clash_pool_ids:
                try:
                    candidates = parse_clash_yaml(clash_yaml)
                    candidates_by_id = {
                        candidate.proxy_id: candidate for candidate in candidates
                    }
                    missing = [
                        proxy_id
                        for proxy_id in clash_pool_ids
                        if proxy_id not in candidates_by_id
                    ]
                    if missing:
                        raise ClashParseError('代理池节点不在当前 Clash YAML 中')
                    bridge_manager = get_proxy_bridge_manager()
                    pool_urls: list[str] = []
                    for proxy_id in clash_pool_ids:
                        candidate = candidates_by_id[proxy_id]
                        preferred_kernel = (
                            'native'
                            if candidate.kernels == ('native',)
                            else (
                                clash_pool_kernels.get(proxy_id)
                                or clash_kernel
                                or 'auto'
                            )
                        )
                        selected_url, selected_kernel = (
                            await bridge_manager.ensure_candidate(
                                candidate,
                                preferred_kernel,
                                auto_download=cfg.get_bool(
                                    'proxy.kernels.auto_download', True
                                ),
                            )
                        )
                        pool_urls.append(selected_url)
                        resolved_pool_kernels[proxy_id] = selected_kernel
                        clash_proxy_metadata[selected_url] = _clash_proxy_metadata(
                            candidate,
                            selected_kernel,
                            _clash_egress_ip(clash_speed_results, proxy_id),
                        )
                    egress_mode = EgressMode.PROXY_POOL
                    base_pool = tuple(pool_urls)
                    res_pool = tuple(pool_urls)
                    clash_url = pool_urls[0]
                    clash_kernel = resolved_pool_kernels[clash_pool_ids[0]]
                except (ClashParseError, KernelBridgeError, RuntimeError) as exc:
                    raise RuntimeError(f'Clash 代理池启动失败：{exc}') from exc
            elif clash_yaml and clash_proxy_id:
                try:
                    candidate = find_clash_candidate(clash_yaml, clash_proxy_id)
                    bridge_manager = get_proxy_bridge_manager()
                    clash_url, clash_kernel = await bridge_manager.ensure_candidate(
                        candidate,
                        clash_kernel,
                        auto_download=cfg.get_bool(
                            'proxy.kernels.auto_download', True
                        ),
                    )
                    clash_proxy_metadata[clash_url] = _clash_proxy_metadata(
                        candidate,
                        clash_kernel,
                        _clash_egress_ip(clash_speed_results, clash_proxy_id),
                    )
                except (ClashParseError, KernelBridgeError, RuntimeError) as exc:
                    raise RuntimeError(f'Clash 全局代理启动失败：{exc}') from exc
            if clash_url and egress_mode != EgressMode.PROXY_POOL:
                egress_mode = EgressMode.SINGLE_PROXY
                base_url = clash_url
                res_url = clash_url
                base_pool = ()
                res_pool = ()

        clearance = resolve_clearance_config(cfg)
        config_sig = (
            clash_enabled,
            clash_yaml,
            clash_proxy_id,
            clash_kernel,
            clash_url,
            clash_pool_ids,
            tuple(sorted(clash_pool_kernels.items())),
            tuple(sorted(resolved_pool_kernels.items())),
            _clash_speed_signature(clash_speed_results),
            egress_mode.value,
            clearance_mode.value,
            base_url,
            res_url,
            base_pool,
            res_pool,
            cfg.get_str("proxy.clearance.flaresolverr_url", ""),
            clearance.cf_cookies,
            clearance.user_agent,
            clearance.cf_clearance,
            clearance.browser,
            cfg.get_int("proxy.clearance.timeout_sec", 60),
        )

        nodes: list[EgressNode] = []
        resource_nodes: list[EgressNode] = []

        if egress_mode == EgressMode.SINGLE_PROXY:
            if base_url:
                nodes.append(
                    EgressNode(
                        node_id="single",
                        proxy_url=base_url,
                        **clash_proxy_metadata.get(base_url, {}),
                    )
                )
            if res_url:
                resource_nodes.append(
                    EgressNode(
                        node_id="res-single",
                        proxy_url=res_url,
                        **clash_proxy_metadata.get(res_url, {}),
                    )
                )

        elif egress_mode == EgressMode.PROXY_POOL:
            for i, url in enumerate(base_pool):
                nodes.append(
                    EgressNode(
                        node_id=f"pool-{i}",
                        proxy_url=url,
                        **clash_proxy_metadata.get(url, {}),
                    )
                )
            for i, url in enumerate(res_pool):
                resource_nodes.append(
                    EgressNode(
                        node_id=f"res-pool-{i}",
                        proxy_url=url,
                        **clash_proxy_metadata.get(url, {}),
                    )
                )

        valid_affinities = {n.proxy_url or "direct" for n in [*nodes, *resource_nodes]}
        if not valid_affinities:
            valid_affinities = {"direct"}

        async with self._lock:
            if self._config_sig == config_sig:
                return
            self._egress_mode = egress_mode
            self._clearance_mode = clearance_mode
            self._nodes = nodes
            self._resource_nodes = resource_nodes
            self._pool_cursor = 0
            self._bundles = {
                key: bundle.model_copy(update={"state": ClearanceBundleState.INVALID})
                for key, bundle in self._bundles.items()
                if key[0] in valid_affinities
            }
            self._refresh_tasks = {
                key: task
                for key, task in self._refresh_tasks.items()
                if key[0] in valid_affinities and not task.done()
            }
            self._config_sig = config_sig

        logger.info(
            "proxy directory loaded: egress_mode={} clearance_mode={} node_count={} resource_node_count={}",
            egress_mode,
            clearance_mode,
            len(nodes),
            len(resource_nodes),
        )
