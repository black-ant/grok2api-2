"""Admin debug-chat endpoints."""

import time
from typing import TYPE_CHECKING
import orjson
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import ValidationError as PydanticValidationError
from app.control.account.commands import ListAccountsQuery
from app.platform.errors import ValidationError
from app.control.model import aliases as model_aliases
from app.control.proxy import acquire_clash_proxy_lease
from app.control.proxy.bridge import KernelBridgeError
from app.control.proxy.clash import ClashParseError

from . import get_repo, _TAG_ADMIN_SYSTEM

if TYPE_CHECKING:
    from app.control.account.repository import AccountRepository

router = APIRouter()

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
    from app.products.openai.router_support import _resolve_model_for_request
    from app.products.openai.routes_chat import _validate_chat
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
