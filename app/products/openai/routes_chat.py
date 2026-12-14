"""Chat Completions endpoint (/v1/chat/completions)."""

from typing import AsyncGenerator, AsyncIterable
import orjson
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from app.platform.auth.middleware import verify_api_key
from app.platform.config.snapshot import get_config
from app.platform.errors import AppError, UpstreamError, ValidationError
from app.platform.logging.logger import logger
from app.control.model import aliases as model_aliases
from app.control.model.enums import ModeId
from .schemas import (
    ChatCompletionRequest,
    VideoConfig,
    ImageConfig,
)
from .chat import completions as chat_completions
from .._sse_keepalive import keepalive_stream

from . import router_support as support
from .router_support import _EFFORT_VALUES, _SSE_HEADERS, _TAG_CHAT, _VALID_ROLES, _image_operation, _message_image_count, _validate_image_edit_n, _validate_image_n

router = APIRouter()


async def _safe_sse(stream: AsyncIterable[str]) -> AsyncGenerator[str, None]:
    """Wrap an SSE stream, converting exceptions to in-band error events."""
    try:
        async for chunk in stream:
            yield chunk
    except AppError as exc:
        payload = orjson.dumps({"error": exc.to_dict()["error"]}).decode()
        yield f"event: error\ndata: {payload}\n\n"
        yield "data: [DONE]\n\n"
    except Exception as exc:
        payload = orjson.dumps(
            {"error": {"message": str(exc), "type": "server_error"}}
        ).decode()
        yield f"event: error\ndata: {payload}\n\n"
        yield "data: [DONE]\n\n"


async def _chain_first_sse(
    first: str, stream: AsyncIterable[str]
) -> AsyncGenerator[str, None]:
    yield first
    async for chunk in stream:
        yield chunk


async def _sse_response_or_error(stream: AsyncIterable[str]):
    """Return an SSE response, or an HTTP error before headers are sent."""
    iterator = keepalive_stream(stream).__aiter__()
    try:
        first = await anext(iterator)
    except StopAsyncIteration:
        return StreamingResponse(
            iter(()), media_type="text/event-stream", headers=_SSE_HEADERS
        )
    except AppError as exc:
        return JSONResponse(exc.to_dict(), status_code=exc.status)
    except Exception as exc:
        logger.exception("chat completions stream failed before first chunk: error={}", exc)
        payload = {"error": {"message": str(exc), "type": "server_error"}}
        return JSONResponse(payload, status_code=500)
    return StreamingResponse(
        _safe_sse(_chain_first_sse(first, iterator)),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )


def _validate_chat(req: ChatCompletionRequest) -> None:
    from app.platform.errors import ValidationError

    if not req.messages:
        raise ValidationError("messages cannot be empty", param="messages")
    for i, msg in enumerate(req.messages):
        if msg.role not in _VALID_ROLES:
            raise ValidationError(
                f"role must be one of {sorted(_VALID_ROLES)}",
                param=f"messages.{i}.role",
            )
    if req.temperature is not None and not (0 <= req.temperature <= 2):
        raise ValidationError(
            "temperature must be between 0 and 2", param="temperature"
        )
    if req.top_p is not None and not (0 <= req.top_p <= 1):
        raise ValidationError("top_p must be between 0 and 1", param="top_p")
    if req.reasoning_effort is not None and req.reasoning_effort not in _EFFORT_VALUES:
        raise ValidationError(
            f"reasoning_effort must be one of {sorted(_EFFORT_VALUES)}",
            param="reasoning_effort",
        )


@router.post(
    "/chat/completions", tags=[_TAG_CHAT], dependencies=[Depends(verify_api_key)]
)
async def chat_completions_endpoint(req: ChatCompletionRequest, request: Request):
    _validate_chat(req)
    resolved = await support._resolve_model_for_request(req.model, request)
    if resolved is None:
        if model_aliases.is_virtual_model(req.model):
            raise UpstreamError(
                f"Virtual model {req.model!r} has no compatible route.",
                status=503,
            )
        raise ValidationError(
            f"Model {req.model!r} does not exist or you do not have access to it.",
            param="model",
            code="model_not_found",
        )
    real_model = resolved.model
    spec = resolved.spec
    request.state.request_log_routing = {
        "model": req.model,
        "resolved_model": real_model,
    }
    if resolved.is_virtual:
        request.state.request_log_routing["virtual_model"] = req.model
        request.state.request_log_routing["model_pool"] = resolved.pool
        request.state.request_log_routing["fallback_candidate_pools"] = (
            model_aliases.fallback_candidate_pools(resolved)
        )
    request.state.request_log_routing["route"] = (
        "console" if spec.is_console_chat() else "grok"
    )

    cfg = get_config()
    is_stream = (
        req.stream if req.stream is not None else cfg.get_bool("features.stream", True)
    )
    messages = [m.model_dump(exclude_none=True) for m in req.messages]
    is_image_model = bool(spec.is_image() or spec.is_image_edit())
    image_references = _message_image_count(messages) if is_image_model else 0
    image_operation = _image_operation(spec, image_references) if is_image_model else ""
    operation = (
        image_operation if is_image_model
        else "video" if spec.is_video()
        else "chat"
    )
    request.state.request_log_operation = operation
    request.state.request_log_streaming = is_stream
    media_usage: dict[str, int] = {}
    if image_operation == "image_edit":
        media_usage["media_input_images"] = image_references
        media_usage["media_output_images"] = (req.image_config or ImageConfig()).n or 1
    elif image_operation == "image":
        media_usage["media_output_images"] = (req.image_config or ImageConfig()).n or 1
    elif spec.is_video():
        media_usage["media_output_seconds"] = (req.video_config or VideoConfig()).seconds or 6
    if media_usage:
        request.state.request_log_usage = media_usage

    try:
        # Dispatch by model capability and whether the request carries images.
        if image_operation == "image_edit":
            from .images import edit as img_edit

            cfg = req.image_config or ImageConfig()
            _validate_image_edit_n(cfg.n or 1, param="image_config.n", model=real_model)
            result = await img_edit(
                model=real_model,
                messages=messages,
                n=cfg.n or 1,
                size=cfg.size or "1024x1024",
                aspect_ratio=cfg.aspect_ratio,
                resolution=cfg.resolution,
                quality=cfg.quality,
                response_format=cfg.response_format or "url",
                stream=is_stream,
                chat_format=True,
            )

        elif image_operation == "image":
            from .images import generate as img_gen

            cfg = req.image_config or ImageConfig()
            size = cfg.size or "1024x1024"
            fmt = cfg.response_format or "url"
            n = cfg.n or 1
            _validate_image_n(real_model, n, param="image_config.n")
            # Extract prompt from last user message.
            prompt = next(
                (
                    m.content
                    for m in reversed(req.messages)
                    if m.role == "user"
                    and isinstance(m.content, str)
                    and m.content.strip()
                ),
                "",
            )
            result = await img_gen(
                model=real_model,
                prompt=prompt or "",
                n=n,
                size=size,
                aspect_ratio=cfg.aspect_ratio,
                resolution=cfg.resolution,
                quality=cfg.quality,
                response_format=fmt,
                stream=is_stream,
                chat_format=True,
            )

        elif spec.is_video():
            from .video import completions as vid_comp

            vcfg = req.video_config or VideoConfig()
            from .video import validate_video_length as _validate_video_length

            if spec.mode_id != ModeId.CONSOLE:
                _validate_video_length(vcfg.seconds or 6)
            result = await vid_comp(
                model=real_model,
                messages=messages,
                stream=is_stream,
                seconds=vcfg.seconds or 6,
                size=vcfg.size or "720x1280",
                resolution_name=vcfg.resolution_name,
                preset=vcfg.preset,
            )

        else:
            # reasoning_effort=None → config default; "none" → off; otherwise → on.
            if req.reasoning_effort is None:
                emit_think: bool | None = None
            else:
                emit_think = req.reasoning_effort != "none"
            result = await chat_completions(
                model=real_model,
                messages=messages,
                stream=is_stream,
                emit_think=emit_think,
                reasoning_effort=req.reasoning_effort,
                tools=req.tools,
                tool_choice=req.tool_choice,
                temperature=req.temperature or 0.8,
                top_p=req.top_p or 0.95,
                model_fallbacks=model_aliases.fallback_candidates(resolved),
                request_log_routing=request.state.request_log_routing,
            )

    except AppError:
        raise
    except Exception as exc:
        logger.exception(
            "chat completions endpoint failed: model={} stream={} error={}",
            real_model,
            is_stream,
            exc,
        )
        if is_stream:
            _err_msg = str(
                exc
            )  # capture before Python clears the except-scope variable

            async def _err_stream():
                payload = orjson.dumps(
                    {"error": {"message": _err_msg, "type": "server_error"}}
                ).decode()
                yield f"event: error\ndata: {payload}\n\n"
                yield "data: [DONE]\n\n"

            return StreamingResponse(
                _err_stream(), media_type="text/event-stream", headers=_SSE_HEADERS
            )
        raise

    if isinstance(result, dict):
        return JSONResponse(result)
    return await _sse_response_or_error(result)
