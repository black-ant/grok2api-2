"""Admin API — router aggregator, shared DI, lightweight endpoints.

All admin endpoints live under ``/admin/api`` with ``verify_admin_key`` guard.
Heavy handlers are split into ``tokens`` and ``batch`` sub-modules.
"""

import asyncio
import re
import time
import uuid
from typing import TYPE_CHECKING, Any, Literal

import orjson
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, RootModel, ValidationError as PydanticValidationError

from app.control.account.backends.factory import get_repository_backend
from app.control.account.commands import ListAccountsQuery
from app.platform.auth.middleware import verify_admin_key
from app.platform.config.snapshot import config
from app.platform.errors import AppError, ErrorKind, ValidationError
from app.platform.logging.logger import logger, reload_file_logging
from app.platform.request_logging import request_log_store
from app.platform.usage_audit import TRACKED_OPERATIONS, period_range
from app.platform.storage import reconcile_local_media_cache_async
from app.control.model import aliases as model_aliases
from app.control.model.cooldown import model_status_snapshot
from app.control.model import registry as model_registry
from app.control.proxy import acquire_clash_proxy_lease
from app.control.proxy.bridge import KernelBridgeError
from app.control.proxy.clash import ClashParseError

if TYPE_CHECKING:
    from app.control.account.refresh import AccountRefreshService
    from app.control.account.repository import AccountRepository

# ---------------------------------------------------------------------------
# Shared DI dependencies — inject via Depends, no try/except per call
# ---------------------------------------------------------------------------

_CFG_CHAR_REPLACEMENTS = str.maketrans(
    {
        "\u2010": "-",
        "\u2011": "-",
        "\u2012": "-",
        "\u2013": "-",
        "\u2014": "-",
        "\u2212": "-",
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u00a0": " ",
        "\u2007": " ",
        "\u202f": " ",
        "\u200b": "",
        "\u200c": "",
        "\u200d": "",
        "\ufeff": "",
    }
)

_STARTUP_ONLY_CONFIG_PREFIXES = (
    "account.storage",
    "account.local",
    "account.redis",
    "account.mysql",
    "account.postgresql",
)


class ConfigPatchRequest(RootModel[dict[str, Any]]):
    """Loose config patch payload with explicit root typing."""


class ModelMappingAppendRequest(BaseModel):
    alias: str
    model: str


class ModelControlRequest(BaseModel):
    """Disable/enable a model or drop it from every virtual-model pool."""

    model: str
    action: Literal["disable", "enable", "remove_mapping"]


_MODEL_MAPPING_MUTATION_LOCK = asyncio.Lock()


def _append_model_to_alias(
    aliases: dict[str, dict[str, Any]],
    alias_name: str,
    model_name: str,
) -> bool:
    pool = aliases.setdefault(alias_name, {"stable": [], "degraded": []})
    if not isinstance(pool, dict):
        pool = {"stable": [], "degraded": []}
    stable = list(pool.get("stable") or [])
    degraded = list(pool.get("degraded") or [])
    if model_name in stable or model_name in degraded:
        return False
    pool["stable"] = [*stable, model_name]
    aliases[alias_name] = pool
    return True


def _alias_pool_snapshot(aliases: dict[str, Any]) -> dict[str, dict[str, list[str]]]:
    snapshot: dict[str, dict[str, list[str]]] = {}
    for alias_name, pool in aliases.items():
        if not isinstance(pool, dict):
            continue
        snapshot[str(alias_name)] = {
            "stable": list(pool.get("stable") or []),
            "degraded": list(pool.get("degraded") or []),
        }
    return snapshot


def _remove_model_from_aliases(
    aliases: dict[str, Any], model_name: str
) -> list[str]:
    """Drop *model_name* from every alias pool; return affected alias names."""

    removed: list[str] = []
    for alias_name, pool in aliases.items():
        if not isinstance(pool, dict):
            continue
        changed = False
        for key in ("stable", "degraded"):
            items = list(pool.get(key) or [])
            filtered = [str(item) for item in items if str(item) != model_name]
            if len(filtered) != len(items):
                pool[key] = filtered
                changed = True
        if changed:
            removed.append(str(alias_name))
    return removed


def _aliases_with_empty_pool(aliases: dict[str, Any]) -> list[str]:
    empty: list[str] = []
    for alias_name, pool in aliases.items():
        if not isinstance(pool, dict):
            continue
        if not (pool.get("stable") or pool.get("degraded")):
            empty.append(str(alias_name))
    return empty


def _sanitize_text(value: Any, *, remove_all_spaces: bool = False) -> str:
    text = "" if value is None else str(value)
    text = text.translate(_CFG_CHAR_REPLACEMENTS)
    if remove_all_spaces:
        text = re.sub(r"\s+", "", text)
    else:
        text = text.strip()
    return text.encode("latin-1", errors="ignore").decode("latin-1")


def _sanitize_proxy_config(payload: dict[str, Any]) -> dict[str, Any]:
    proxy = payload.get("proxy")
    if not isinstance(proxy, dict):
        return dict(payload)

    sanitized = dict(proxy)
    changed = False

    def _sanitize_fields(target: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        normalized = dict(target)
        local_changed = False
        for key, strip_spaces in [
            ("user_agent", False),
            ("cf_cookies", False),
            ("cf_clearance", True),
        ]:
            if key not in normalized:
                continue
            raw = normalized[key]
            val = _sanitize_text(raw, remove_all_spaces=strip_spaces)
            if val != raw:
                normalized[key] = val
                local_changed = True
        return normalized, local_changed

    sanitized, changed = _sanitize_fields(sanitized)

    clearance = sanitized.get("clearance")
    if isinstance(clearance, dict):
        sanitized_clearance, clearance_changed = _sanitize_fields(clearance)
        if clearance_changed:
            sanitized["clearance"] = sanitized_clearance
            changed = True

    if not changed:
        return dict(payload)

    logger.warning("admin config payload sanitized before save: section=proxy")
    result = dict(payload)
    result["proxy"] = sanitized
    return result


def _iter_patch_paths(value: Any, prefix: str = ""):
    if isinstance(value, dict):
        for key, child in value.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            if isinstance(child, dict):
                yield from _iter_patch_paths(child, path)
            else:
                yield path


def _ensure_runtime_patch_allowed(payload: dict[str, Any]) -> None:
    for path in _iter_patch_paths(payload):
        for blocked in _STARTUP_ONLY_CONFIG_PREFIXES:
            if path == blocked or path.startswith(f"{blocked}."):
                raise ValidationError(
                    "Storage config is startup-only and must be set via env",
                    param=path,
                    code="startup_only_config",
                )


def _patch_touches_prefix(payload: dict[str, Any], prefix: str) -> bool:
    return any(
        path == prefix or path.startswith(f"{prefix}.")
        for path in _iter_patch_paths(payload)
    )


def get_repo(request: Request) -> "AccountRepository":
    """Resolve the singleton AccountRepository from app state."""
    return request.app.state.repository


def get_refresh_svc(request: Request) -> "AccountRefreshService":
    """Resolve the singleton AccountRefreshService from app state."""
    return request.app.state.refresh_service


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------

router = APIRouter(prefix="/admin/api", dependencies=[Depends(verify_admin_key)])
_TAG_ADMIN_SYSTEM = "Admin - System"

# Mount sub-modules
from .tokens import router as _tokens_router  # noqa: E402
from .batch import router as _batch_router  # noqa: E402
from .assets import router as _assets_router  # noqa: E402
from .cache import router as _cache_router  # noqa: E402
from .capability import router as _capability_router  # noqa: E402
from .proxy import router as _proxy_router  # noqa: E402

router.include_router(_tokens_router)
router.include_router(_batch_router)
router.include_router(_assets_router)
router.include_router(_cache_router)
router.include_router(_capability_router)
router.include_router(_proxy_router)


# ---------------------------------------------------------------------------
# Lightweight inline endpoints (no separate file needed)
# ---------------------------------------------------------------------------


@router.get("/verify", tags=[_TAG_ADMIN_SYSTEM])
async def admin_verify():
    return {"status": "success"}


@router.get("/config", tags=[_TAG_ADMIN_SYSTEM])
async def get_config_endpoint():
    return Response(
        content=orjson.dumps(config.raw()),
        media_type="application/json",
    )


@router.post("/config", tags=[_TAG_ADMIN_SYSTEM])
async def update_config(req: ConfigPatchRequest):
    from app.control.account.runtime import reconcile_refresh_runtime

    patch = _sanitize_proxy_config(req.root)
    _ensure_runtime_patch_allowed(patch)
    cache_local_changed = _patch_touches_prefix(patch, "cache.local")
    await config.update(patch)
    # config.update() only writes to the backend and invalidates the in-memory
    # snapshot (_version = None); it does not refresh the data.  load() is
    # required here so that get_str/get_int calls below return the new values.
    await config.load()
    reload_file_logging(
        file_level=config.get_str("logging.file_level", "") or None,
        max_files=config.get_int("logging.max_files", 7),
    )
    if cache_local_changed:
        await reconcile_local_media_cache_async()
    strategy_name = reconcile_refresh_runtime()
    return {
        "status": "success",
        "message": "配置已更新",
        "selection_strategy": strategy_name,
    }


@router.get("/storage", tags=[_TAG_ADMIN_SYSTEM])
async def get_storage_mode():
    return {"type": get_repository_backend()}


@router.get("/status", tags=[_TAG_ADMIN_SYSTEM])
async def runtime_status():
    from app.control.account.runtime import reconcile_refresh_runtime
    from app.dataplane.account import _directory

    if _directory is None:
        raise AppError(
            "Account directory not initialised",
            kind=ErrorKind.SERVER,
            code="directory_not_initialised",
            status=503,
        )
    strategy_name = reconcile_refresh_runtime()
    return Response(
        content=orjson.dumps(
            {
                "status": "ok",
                "size": _directory.size,
                "revision": _directory.revision,
                "selection_strategy": strategy_name,
            }
        ),
        media_type="application/json",
    )


def _request_log_side_summary(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {"content_type": "", "bytes": 0, "truncated": False}
    return {
        "content_type": payload.get("content_type") or "",
        "bytes": payload.get("bytes") or 0,
        "truncated": bool(payload.get("truncated")),
    }


def _summarize_request_log(entry: dict[str, Any]) -> dict[str, Any]:
    """List rows only need metadata; bodies and headers load on demand."""
    summary = {
        key: value
        for key, value in entry.items()
        if key not in {"request", "response", "audit", "query_params"}
    }
    summary["request"] = _request_log_side_summary(entry.get("request"))
    summary["response"] = _request_log_side_summary(entry.get("response"))
    return summary


@router.get("/request-logs", tags=[_TAG_ADMIN_SYSTEM])
async def get_request_logs(
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    status: Literal["all", "2xx", "3xx", "4xx", "5xx"] = Query("all"),
):
    total = await request_log_store.count(status_class=status)
    return Response(
        content=orjson.dumps(
            {
                "retention_days": request_log_store.retention_days,
                "max_entries": request_log_store.max_entries,
                "retained_dates": request_log_store.retained_dates(),
                "total": total,
                "limit": limit,
                "offset": offset,
                "status": status,
                "items": [
                    _summarize_request_log(item)
                    for item in await request_log_store.list(
                        limit=limit, offset=offset, status_class=status
                    )
                ],
            }
        ),
        media_type="application/json",
    )


@router.get("/request-logs/{request_id}", tags=[_TAG_ADMIN_SYSTEM])
async def get_request_log_detail(request_id: str):
    if not re.fullmatch(r"[0-9a-f]{12}", request_id):
        raise ValidationError(
            "Invalid request log id",
            param="request_id",
            code="invalid_request_log_id",
        )
    entry = await request_log_store.get(request_id)
    if entry is None:
        raise AppError(
            "Request log not found",
            kind=ErrorKind.VALIDATION,
            code="request_log_not_found",
            status=404,
        )
    return Response(content=orjson.dumps(entry), media_type="application/json")


def _validate_audit_filters(period: str, operation: str | None) -> tuple[float, float, str, str]:
    if operation and operation not in TRACKED_OPERATIONS:
        raise ValidationError(
            f"Unsupported audit operation: {operation}",
            param="operation",
            code="invalid_audit_operation",
        )
    try:
        return period_range(period)
    except ValueError as exc:
        raise ValidationError(str(exc), param="period", code="invalid_audit_period") from exc


@router.get("/request-audits", tags=[_TAG_ADMIN_SYSTEM])
async def get_request_audits(
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    period: str = Query("24h"),
    operation: str | None = Query(None),
    model: str | None = Query(None),
    status: int | None = Query(None, ge=100, le=599),
):
    start_ts, end_ts, start_at, end_at = _validate_audit_filters(period, operation)
    total, items = await request_log_store.audit_page(
        limit=limit,
        offset=offset,
        start_ts=start_ts,
        end_ts=end_ts,
        operation=operation,
        model=model,
        status=status,
    )
    return Response(
        content=orjson.dumps(
            {
                "period": period,
                "range": {"start": start_at, "end": end_at},
                "retention_days": request_log_store.retention_days,
                "max_entries": request_log_store.max_entries,
                "retained_dates": request_log_store.retained_dates(),
                "total": total,
                "limit": limit,
                "offset": offset,
                "items": items,
            }
        ),
        media_type="application/json",
    )


@router.get("/request-audits/summary", tags=[_TAG_ADMIN_SYSTEM])
async def get_request_audit_summary(
    period: str = Query("24h"),
    operation: str | None = Query(None),
    model: str | None = Query(None),
    status: int | None = Query(None, ge=100, le=599),
):
    _validate_audit_filters(period, operation)
    summary = await request_log_store.audit_summary(
        period=period,
        operation=operation,
        model=model,
        status=status,
    )
    summary["retention_days"] = request_log_store.retention_days
    summary["max_entries"] = request_log_store.max_entries
    summary["retained_dates"] = request_log_store.retained_dates()
    return Response(content=orjson.dumps(summary), media_type="application/json")

@router.get("/debug/chat/models", tags=[_TAG_ADMIN_SYSTEM])
async def list_debug_chat_models():
    virtual_models = [
        {
            "id": resolved.requested_model,
            "name": resolved.requested_model,
            "pool": "virtual",
            "console": resolved.spec.is_console_chat(),
            "virtual": True,
            "resolved_model": resolved.model,
        }
        for resolved in model_aliases.list_virtual_models()
        if resolved.spec.is_chat() or resolved.spec.is_console_chat()
    ]
    models = [
        {
            "id": spec.model_name,
            "name": spec.public_name,
            "pool": spec.pool_name(),
            "console": spec.is_console_chat(),
            "virtual": False,
        }
        for spec in model_registry.list_enabled()
        if spec.is_chat() or spec.is_console_chat()
    ]
    return Response(
        content=orjson.dumps({"object": "list", "data": [*virtual_models, *models]}),
        media_type="application/json",
    )


@router.get("/model-mapping", tags=[_TAG_ADMIN_SYSTEM])
async def get_model_mapping():
    aliases = model_aliases.alias_config_map()
    degradation = model_status_snapshot()
    models = [
        {
            "id": spec.model_name,
            "name": spec.public_name,
            "pool": spec.pool_name(),
            "capability": int(spec.capability),
            "console": spec.is_console_chat(),
            "image": spec.is_image(),
            "image_edit": spec.is_image_edit(),
            "video": spec.is_video(),
            "chat": spec.is_chat(),
            "supported_in_api": bool(spec.supported_in_api),
            "availability_note": spec.availability_note,
            "access": model_registry.access_tier(spec),
            "access_note": model_registry.access_note(spec),
            "degradation": degradation.get(spec.model_name, {"status": "normal"}),
        }
        for spec in model_registry.list_enabled()
    ]
    return Response(
        content=orjson.dumps({
            "object": "model_mapping",
            "data": {
                "aliases": aliases,
                "models": models,
                "disabled": sorted(model_registry.disabled_models()),
            },
        }),
        media_type="application/json",
    )


@router.get("/model-routing", tags=[_TAG_ADMIN_SYSTEM])
async def get_model_routing():
    return Response(
        content=orjson.dumps({
            "object": "model_routing",
            "data": model_aliases.routing_snapshot(),
        }),
        media_type="application/json",
    )


@router.post("/model-mapping", tags=[_TAG_ADMIN_SYSTEM])
async def update_model_mapping(req: ConfigPatchRequest):
    patch = req.root
    aliases = patch.get("models", {}).get("aliases") if isinstance(patch, dict) else None
    if not isinstance(aliases, dict):
        raise ValidationError("models.aliases must be an object", param="models.aliases")

    mutation_id = uuid.uuid4().hex[:12]
    logger.info(
        "admin model mapping replace start: mutation_id={} aliases={}",
        mutation_id,
        _alias_pool_snapshot(aliases),
    )
    async with _MODEL_MAPPING_MUTATION_LOCK:
        normalized = model_aliases.normalize_alias_config(aliases)
        for alias_name, alias_cfg in model_aliases.alias_config_map().items():
            normalized.setdefault(alias_name, alias_cfg)

        await config.update({"models": {"aliases": normalized}})
        await config.load()
        model_aliases.reset_runtime_state()
        saved_aliases = model_aliases.alias_config_map()
    logger.info(
        "admin model mapping replace saved: mutation_id={} aliases={}",
        mutation_id,
        _alias_pool_snapshot(saved_aliases),
    )
    return {"status": "success", "message": "模型映射已更新", "mutation_id": mutation_id}


@router.post("/model-mapping/append", tags=[_TAG_ADMIN_SYSTEM])
async def append_model_mapping(req: ModelMappingAppendRequest):
    alias_name = req.alias.strip()
    model_name = req.model.strip()
    mutation_id = uuid.uuid4().hex[:12]
    async with _MODEL_MAPPING_MUTATION_LOCK:
        await config.load()
        aliases = model_aliases.alias_config_map()

        before_aliases = _alias_pool_snapshot(aliases)
        added = _append_model_to_alias(aliases, alias_name, model_name)
        normalized = model_aliases.normalize_alias_config(aliases)
        await config.update({"models": {"aliases": normalized}})
        await config.load()
        model_aliases.reset_runtime_state()
        saved_aliases = model_aliases.alias_config_map()

    logger.info(
        "admin model mapping append: mutation_id={} alias={} model={} added={} before={} after={}",
        mutation_id,
        alias_name,
        model_name,
        added,
        before_aliases,
        _alias_pool_snapshot(saved_aliases),
    )
    return {
        "status": "success",
        "added": added,
        "mutation_id": mutation_id,
        "data": {"aliases": saved_aliases},
    }


@router.post("/model-control", tags=[_TAG_ADMIN_SYSTEM])
async def control_model(req: ModelControlRequest):
    """Disable/enable a model or drop it from every virtual-model pool."""
    model_name = req.model.strip()
    action = req.action
    if not model_name:
        raise ValidationError("model must not be empty", param="model")
    if model_registry.get(model_name) is None:
        raise ValidationError(
            f"Unknown model: {model_name}",
            param="model",
            code="unknown_model",
        )

    mutation_id = uuid.uuid4().hex[:12]
    async with _MODEL_MAPPING_MUTATION_LOCK:
        await config.load()
        if action in ("disable", "enable"):
            disabled = list(dict.fromkeys(config.get_list("models.disabled", [])))
            if action == "disable":
                if model_name not in disabled:
                    disabled.append(model_name)
            else:
                disabled = [item for item in disabled if item != model_name]
            await config.update({"models": {"disabled": disabled}})
            await config.load()
            model_aliases.reset_runtime_state()
            logger.info(
                "admin model control: mutation_id={} action={} model={} disabled={}",
                mutation_id,
                action,
                model_name,
                disabled,
            )
            return {
                "status": "success",
                "action": action,
                "model": model_name,
                "disabled": disabled,
                "mutation_id": mutation_id,
            }

        aliases = model_aliases.alias_config_map()
        empty_before = set(_aliases_with_empty_pool(aliases))
        removed = _remove_model_from_aliases(aliases, model_name)
        empty = [
            name
            for name in _aliases_with_empty_pool(aliases)
            if name not in empty_before
        ]
        if empty:
            raise ValidationError(
                f"{', '.join(empty)} would lose every candidate model; disable the model instead",
                param="model",
                code="alias_would_be_empty",
            )
        normalized = model_aliases.normalize_alias_config(aliases)
        for alias_name, alias_cfg in model_aliases.alias_config_map().items():
            normalized.setdefault(alias_name, alias_cfg)
        await config.update({"models": {"aliases": normalized}})
        await config.load()
        model_aliases.reset_runtime_state()
    logger.info(
        "admin model control: mutation_id={} action=remove_mapping model={} aliases={}",
        mutation_id,
        model_name,
        removed,
    )
    return {
        "status": "success",
        "action": action,
        "model": model_name,
        "removed_aliases": removed,
        "mutation_id": mutation_id,
    }


@router.get("/debug/chat/tokens", tags=[_TAG_ADMIN_SYSTEM])
async def list_debug_chat_tokens(repo: "AccountRepository" = Depends(get_repo)):
    all_items: list = []
    page_num = 1
    while True:
        page = await repo.list_accounts(ListAccountsQuery(page=page_num, page_size=2000))
        all_items.extend(page.items)
        if page_num * 2000 >= page.total:
            break
        page_num += 1

    tokens = [
        {
            "token": record.token,
            "label": f"{record.token[:8]}...{record.token[-8:]} · {record.pool or 'basic'} · {record.status}",
            "pool": record.pool or "basic",
            "status": record.status,
            "tags": record.tags or [],
        }
        for record in all_items
        if not getattr(record, "deleted_at", None)
    ]
    return Response(
        content=orjson.dumps({"object": "list", "data": tokens}),
        media_type="application/json",
    )


@router.post("/debug/chat", tags=[_TAG_ADMIN_SYSTEM])
async def debug_chat(req: Request):
    from app.products.openai.chat import completions as chat_completions
    from app.products.openai.router import (
        _resolve_model_for_request,
        _validate_chat,
    )
    from app.products.openai.schemas import ChatCompletionRequest

    try:
        payload = await req.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")
    try:
        force_token = str(payload.pop("token", "") or "").strip() or None
        proxy_id = str(payload.pop("proxy_id", "") or "").strip() or None
        chat_req = ChatCompletionRequest.model_validate(payload)
    except PydanticValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors()) from exc
    _validate_chat(chat_req)

    resolved = await _resolve_model_for_request(chat_req.model, req)
    if resolved is None:
        raise ValidationError(
            f"Model {chat_req.model!r} does not exist or you do not have access to it.",
            param="model",
            code="model_not_found",
        )
    real_model = resolved.model
    request_state = getattr(req, "state", None)
    if request_state is not None:
        routing = getattr(request_state, "request_log_routing", None)
        if not isinstance(routing, dict):
            routing = {}
            request_state.request_log_routing = routing
        routing.update({"model": chat_req.model, "resolved_model": real_model})
        if resolved.is_virtual:
            routing.update(
                {"virtual_model": chat_req.model, "model_pool": resolved.pool}
            )

    proxy_lease = None
    proxy_kernel = None
    if proxy_id:
        try:
            proxy_lease, proxy_kernel = await acquire_clash_proxy_lease(proxy_id)
        except (ClashParseError, KernelBridgeError, RuntimeError) as exc:
            raise ValidationError(
                str(exc), param="proxy_id", code="invalid_proxy_id"
            ) from exc

    if proxy_lease is not None:
        if request_state is not None:
            routing = getattr(request_state, 'request_log_routing', None)
            if not isinstance(routing, dict):
                routing = {}
                request_state.request_log_routing = routing
            routing['proxy'] = proxy_lease.request_log_proxy()

    started = time.perf_counter()
    messages = [m.model_dump(exclude_none=True) for m in chat_req.messages]
    result = await chat_completions(
        model=real_model,
        messages=messages,
        stream=False,
        emit_think=None if chat_req.reasoning_effort is None else chat_req.reasoning_effort != "none",
        tools=chat_req.tools,
        tool_choice=chat_req.tool_choice,
        temperature=chat_req.temperature if chat_req.temperature is not None else 0.8,
        top_p=chat_req.top_p if chat_req.top_p is not None else 0.95,
        proxy_lease=proxy_lease,
        force_token=force_token,
        model_fallbacks=model_aliases.fallback_candidates(resolved),
        request_log_routing=getattr(request_state, "request_log_routing", None),
    )
    return Response(
        content=orjson.dumps(
            {
                "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                "request": {
                    "model": chat_req.model,
                    "messages": messages,
                    "stream": False,
                    "reasoning_effort": chat_req.reasoning_effort,
                    "temperature": chat_req.temperature,
                    "top_p": chat_req.top_p,
                    "tools": chat_req.tools,
                    "tool_choice": chat_req.tool_choice,
                    "token": force_token,
                    "proxy_id": proxy_id,
                    "proxy_kernel": proxy_kernel,
                },
                "response": result,
            }
        ),
        media_type="application/json",
    )


@router.post("/sync", tags=[_TAG_ADMIN_SYSTEM])
async def force_sync():
    from app.dataplane.account import _directory

    if _directory is None:
        raise AppError(
            "Account directory not initialised",
            kind=ErrorKind.SERVER,
            code="directory_not_initialised",
            status=503,
        )
    changed = await _directory.sync_if_changed()
    return Response(
        content=orjson.dumps({"changed": changed, "revision": _directory.revision}),
        media_type="application/json",
    )


__all__ = ["router", "get_repo", "get_refresh_svc"]
