"""Global proxy management APIs."""

from typing import Any

from fastapi import APIRouter
from fastapi.responses import StreamingResponse

from app.control.proxy.clash import (
    ClashParseError,
    parse_clash_yaml,
)
from app.control.proxy.bridge import KernelBridgeError, get_proxy_bridge_manager
from app.control.proxy.kernels import normalize_kernel
from app.control.proxy.speedtest import (
    iter_clash_candidate_results,
    test_clash_candidates,
)
from app.platform.config.snapshot import config
from app.platform.errors import ValidationError
from .proxy_admin_support import ClashParseRequest as ClashParseRequest, ClashApplyRequest as ClashApplyRequest, ClashSpeedTestRequest as ClashSpeedTestRequest, _draft_yaml as _draft_yaml, _unique_ids as _unique_ids, _pool_proxy_ids as _pool_proxy_ids, _pool_kernels as _pool_kernels, _public_candidates as _public_candidates, _speed_results as _speed_results, _persistable_speed_results as _persistable_speed_results, _request_proxy_ids as _request_proxy_ids, _parse_error as _parse_error, _prepare_speed_test as _prepare_speed_test, _persist_speed_results as _persist_speed_results, _prune_failed_pool_nodes as _prune_failed_pool_nodes, _sse_event as _sse_event, _state as _state  # noqa: F401

router = APIRouter(prefix="/proxy", tags=["Admin - Proxy"])

@router.get("/clash")
async def get_clash_state():
    return _state()

@router.post("/clash/parse")
async def parse_clash(req: ClashParseRequest):
    try:
        parse_clash_yaml(req.yaml)
    except ClashParseError as exc:
        raise _parse_error(exc, param="yaml") from exc

    raw_yaml = req.yaml.strip()
    await config.update({"proxy": {"clash": {"draft_yaml": raw_yaml}}})
    await config.load()
    return {"status": "success", **_state()}

@router.post("/clash/test")
async def test_clash(req: ClashSpeedTestRequest):
    prepared = await _prepare_speed_test(req)
    results = await test_clash_candidates(
        prepared["candidates"],
        prepared["bridge_manager"],
        target_url=prepared["target_url"],
        timeout_sec=prepared["timeout_sec"],
        preferred_kernel=prepared["preferred_kernel"],
        preferred_kernels=prepared["preferred_kernels"],
        auto_download=prepared["auto_download"],
        keep_proxy_ids=prepared["keep_proxy_ids"],
        concurrency=prepared["concurrency"],
    )
    merged_results = _speed_results()
    merged_results.update(results)
    await _persist_speed_results(merged_results)
    removed_ids = await _prune_failed_pool_nodes(prepared, results)
    await config.load()
    return {
        "status": "success",
        "results": results,
        "removed_proxy_ids": removed_ids,
        **_state(),
    }

@router.post("/clash/test/stream")
async def stream_clash_test(req: ClashSpeedTestRequest):
    prepared = await _prepare_speed_test(req)
    candidates = prepared["candidates"]

    async def _stream():
        results: dict[str, dict[str, Any]] = {}
        merged_results = _speed_results()
        total = len(candidates)
        yield _sse_event({"type": "started", "total": total})
        try:
            async for proxy_id, result in iter_clash_candidate_results(
                candidates,
                prepared["bridge_manager"],
                target_url=prepared["target_url"],
                timeout_sec=prepared["timeout_sec"],
                preferred_kernel=prepared["preferred_kernel"],
                preferred_kernels=prepared["preferred_kernels"],
                auto_download=prepared["auto_download"],
                keep_proxy_ids=prepared["keep_proxy_ids"],
                concurrency=prepared["concurrency"],
            ):
                results[proxy_id] = result
                merged_results[proxy_id] = result
                yield _sse_event(
                    {
                        "type": "result",
                        "proxy_id": proxy_id,
                        "result": result,
                        "completed": len(results),
                        "total": total,
                    }
                )
                await _persist_speed_results(merged_results)
            removed_ids = await _prune_failed_pool_nodes(prepared, results)
            await config.load()
            yield _sse_event(
                {
                    "type": "done",
                    "results": results,
                    "removed_proxy_ids": removed_ids,
                    "state": _state(),
                }
            )
        except Exception as exc:
            yield _sse_event(
                {"type": "error", "message": str(exc) or "测速失败"}
            )

    return StreamingResponse(
        _stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )

@router.post("/clash/kernels/{kernel}/download")
async def download_clash_kernel(kernel: str):
    normalized = normalize_kernel(kernel)
    if not normalized or normalized == "native":
        raise ValidationError("native 不需要下载代理内核", param="kernel")
    manager = get_proxy_bridge_manager()
    try:
        status = await manager.kernel_manager.download(normalized)
    except (KernelBridgeError, RuntimeError) as exc:
        raise ValidationError(str(exc), param="kernel", code="kernel_download_failed") from exc
    return {"status": "success", "kernel": status.public_dict()}

@router.post("/clash")
async def apply_clash(req: ClashApplyRequest):
    if not req.enabled:
        get_proxy_bridge_manager().stop_all()
        await config.update({"proxy": {"clash": {"enabled": False}}})
        await config.load()
        return {"status": "success", **_state()}

    raw_yaml = req.yaml if req.yaml is not None else _draft_yaml()
    try:
        candidates = parse_clash_yaml(raw_yaml)
    except ClashParseError as exc:
        raise _parse_error(exc, param="yaml") from exc

    candidates_by_id = {candidate.proxy_id: candidate for candidate in candidates}
    requested_ids = _request_proxy_ids(req)
    if not requested_ids:
        raise ValidationError("请选择至少一个节点加入代理池", param="proxy_ids")
    missing = [proxy_id for proxy_id in requested_ids if proxy_id not in candidates_by_id]
    if missing:
        raise ValidationError("所选节点不在当前 YAML 中", param="proxy_ids")

    pool_ids = [
        proxy_id
        for proxy_id in _pool_proxy_ids()
        if proxy_id in candidates_by_id
    ]
    pool_ids = _unique_ids(pool_ids + requested_ids)
    unsupported = [
        candidates_by_id[proxy_id]
        for proxy_id in pool_ids
        if not candidates_by_id[proxy_id].supported
    ]
    if unsupported:
        candidate = unsupported[0]
        raise ValidationError(
            candidate.reason or "所选节点不可用",
            param="proxy_ids",
            code="invalid_clash_config",
        )

    bridge_manager = get_proxy_bridge_manager()
    preferred_kernel = normalize_kernel(req.selected_kernel)
    requested_kernels = req.pool_kernels or {}
    configured_kernels = _pool_kernels()
    actual_kernels: dict[str, str] = {}
    selected_urls: dict[str, str] = {}
    try:
        for proxy_id in pool_ids:
            candidate = candidates_by_id[proxy_id]
            if candidate.kernels == ("native",):
                node_kernel = "native"
            else:
                node_kernel = normalize_kernel(requested_kernels.get(proxy_id))
                if not node_kernel:
                    node_kernel = normalize_kernel(configured_kernels.get(proxy_id))
                if not node_kernel:
                    node_kernel = preferred_kernel
            selected_url, selected_kernel = await bridge_manager.ensure_candidate(
                candidate,
                node_kernel,
                auto_download=config.get_bool("proxy.kernels.auto_download", True),
            )
            selected_urls[proxy_id] = selected_url
            actual_kernels[proxy_id] = selected_kernel
    except (KernelBridgeError, RuntimeError) as exc:
        raise ValidationError(
            str(exc), param="selected_kernel", code="kernel_not_ready"
        ) from exc

    selected_proxy_id = requested_ids[-1]
    selected_name = (
        candidates_by_id[selected_proxy_id].name
        if len(pool_ids) == 1
        else f"代理池（{len(pool_ids)} 个节点）"
    )
    patch = {
        "proxy": {
            "clash": {
                "enabled": True,
                "yaml": raw_yaml.strip(),
                "draft_yaml": raw_yaml.strip(),
                "selected_proxy_id": selected_proxy_id,
                "selected_proxy_name": selected_name,
                "selected_kernel": actual_kernels[selected_proxy_id],
                "selected_url": selected_urls[pool_ids[0]],
                "pool_proxy_ids": pool_ids,
                "pool_kernels": actual_kernels,
            }
        }
    }
    await config.update(patch)
    await config.load()
    return {"status": "success", **_state()}

__all__ = ["router"]
