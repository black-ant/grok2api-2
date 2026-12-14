"""Responses API endpoint (/v1/responses)."""

from typing import AsyncGenerator
import orjson
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from app.platform.auth.middleware import verify_api_key
from app.platform.config.snapshot import get_config
from app.control.model import aliases as model_aliases
from .schemas import (
    ResponsesCreateRequest,
)
from .._sse_keepalive import keepalive_stream

from . import router_support as support
from .router_support import _SSE_HEADERS, _TAG_RESPONSES

router = APIRouter()


async def _safe_sse_responses(stream) -> AsyncGenerator[str, None]:
    """SSE wrapper that converts errors to Responses API error events."""
    try:
        async for chunk in keepalive_stream(stream):
            yield chunk
    except Exception as exc:
        from app.platform.errors import AppError

        if isinstance(exc, AppError):
            err = exc.to_dict()["error"]
        else:
            err = {
                "message": str(exc),
                "type": "server_error",
                "code": None,
                "param": None,
            }
        payload = orjson.dumps({"type": "error", **err}).decode()
        yield f"event: error\ndata: {payload}\n\n"
        yield "data: [DONE]\n\n"


@router.post(
    "/responses", tags=[_TAG_RESPONSES], dependencies=[Depends(verify_api_key)]
)
async def responses_endpoint(req: ResponsesCreateRequest, request: Request):
    from app.platform.errors import ValidationError as _ValidationError

    resolved = await support._resolve_model_for_request(req.model, request)
    if resolved is None:
        raise _ValidationError(
            f"Model {req.model!r} does not exist or you do not have access to it.",
            param="model",
            code="model_not_found",
        )
    request.state.request_log_routing = {
        "model": req.model,
        "resolved_model": resolved.model,
    }
    if resolved.is_virtual:
        request.state.request_log_routing["virtual_model"] = req.model
        request.state.request_log_routing["model_pool"] = resolved.pool
        request.state.request_log_routing["fallback_candidate_pools"] = (
            model_aliases.fallback_candidate_pools(resolved)
        )
    request.state.request_log_routing["route"] = (
        "console" if resolved.spec.is_console_chat() else "grok"
    )
    request.state.request_log_operation = "responses"
    if not req.input:
        raise _ValidationError("input cannot be empty", param="input")

    cfg = get_config()
    is_stream = (
        req.stream if req.stream is not None else cfg.get_bool("features.stream", True)
    )
    request.state.request_log_streaming = is_stream

    # Map reasoning param → emit_think flag.
    # reasoning=None → use config; reasoning.effort="none" → off; otherwise on.
    reasoning_effort = None
    if req.reasoning is None:
        emit_think = cfg.get_bool("features.thinking", True)
    else:
        reasoning_effort = req.reasoning.get("effort") if isinstance(req.reasoning, dict) else None
        emit_think = reasoning_effort != "none"

    from .responses import create as responses_create

    result = await responses_create(
        model=resolved.model,
        input_val=req.input,
        instructions=req.instructions,
        stream=is_stream,
        emit_think=emit_think,
        reasoning_effort=reasoning_effort,
        temperature=req.temperature or 0.8,
        top_p=req.top_p or 0.95,
        tools=req.tools or None,
        tool_choice=req.tool_choice,
        request_log_routing=request.state.request_log_routing,
    )

    if isinstance(result, dict):
        return JSONResponse(result)
    return StreamingResponse(
        _safe_sse_responses(result),
        media_type = "text/event-stream",
        headers    = _SSE_HEADERS,
    )
