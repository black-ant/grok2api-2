"""Image generation entry point (console + app-chat pipelines)."""

import time
from typing import Any, AsyncGenerator
import orjson
from app.platform.logging.logger import logger
from app.platform.config.snapshot import get_config
from app.platform.errors import RateLimitError, UpstreamError, ValidationError
from app.platform.runtime.clock import now_s
from app.control.model.registry import resolve as resolve_model
from app.control.account.enums import FeedbackKind
from app.dataplane.reverse.transport.imagine_ws import stream_images
from ._format import (
    make_chat_response,
    make_response_id,
    make_stream_chunk,
    make_thinking_chunk,
)
from app.products._chat_shared import (
    _feedback_kind,
)

from .images_common import _ImageOutput, _LITE_IMAGE_MODELS, _PRO_IMAGE_MODELS, _console_image_content, _console_image_stream, _is_console_image_model, _normalize_response_format, _output_content, _resolve_image_output, _run_console_image_request, resolve_aspect_ratio
from .images_lite import _append_reason_update, _clamp_progress, _compute_progress_percent, _generate_lite, _progress_reason


async def generate(
    *,
    model:           str,
    prompt:          str,
    n:               int  = 1,
    size:            str  = "1024x1024",
    response_format: str  = "url",
    aspect_ratio:    str | None = None,
    resolution:      str | None = None,
    quality:         str | None = None,
    stream:          bool = False,
    chat_format:     bool = False,
) -> dict | AsyncGenerator[str, None]:
    """Generate images.

    Routes to the appropriate backend based on model:
      grok-imagine-image-lite  → chat endpoint (fast quota, no aspect-ratio control)
      grok-imagine-image       → WebSocket speed mode (super+)
      grok-imagine-image-pro   → WebSocket quality mode (super+)

    Returns:
      Non-streaming: OpenAI images.generations dict, or chat dict if chat_format=True.
      Streaming:     async generator of SSE strings.
    """
    cfg          = get_config()
    spec         = resolve_model(model)
    if _is_console_image_model(spec):
        from app.dataplane.reverse.protocol.xai_console_media import (
            normalize_image_quality,
            normalize_image_ratio,
            normalize_image_resolution,
        )
        from app.dataplane.reverse.transport.console_media import generate_image

        if not prompt.strip():
            raise ValidationError("prompt cannot be empty", param="prompt")
        if not 1 <= n <= 10:
            raise ValidationError("n must be between 1 and 10", param="n")
        try:
            ratio = normalize_image_ratio(aspect_ratio, size)
            normalized_resolution = normalize_image_resolution(resolution)
            normalized_quality = normalize_image_quality(model, quality)
        except ValueError as exc:
            raise ValidationError(str(exc), param="image") from exc
        response_id = make_response_id()

        async def _request(token: str) -> dict[str, Any]:
            return await generate_image(
                token,
                model=model,
                prompt=prompt,
                count=n,
                response_format=response_format,
                aspect_ratio=ratio,
                resolution=normalized_resolution,
                quality=normalized_quality,
            )

        if stream:
            async def _stream() -> AsyncGenerator[str, None]:
                result = await _run_console_image_request(spec=spec, runner=_request)
                async for chunk in _console_image_stream(
                    model=model,
                    result=result,
                    response_id=response_id,
                ):
                    yield chunk

            return _stream()

        result = await _run_console_image_request(spec=spec, runner=_request)
        if not chat_format:
            return result
        contents = [
            _console_image_content(item)
            for item in result.get("data", [])
            if isinstance(item, dict)
        ]
        return make_chat_response(
            model,
            "\n\n".join(item for item in contents if item),
            prompt_content=prompt,
            response_id=response_id,
        )
    aspect_ratio = resolve_aspect_ratio(size)
    enable_nsfw  = cfg.get_bool("features.enable_nsfw", True)

    from app.dataplane.account import _directory as _acct_dir
    if _acct_dir is None:
        raise RateLimitError("Account directory not initialised")

    # Lite model: chat-based generation (no WS, ignores aspect_ratio).
    if model in _LITE_IMAGE_MODELS:
        return await _generate_lite(
            spec            = spec,
            prompt          = prompt,
            n               = n,
            response_format = response_format,
            stream          = stream,
            chat_format     = chat_format,
        )

    acct = await _acct_dir.reserve_any(
        spec.pool_candidates(),
        now_s_override=now_s(),
    )
    if acct is None:
        raise RateLimitError("No available accounts for image generation")

    token       = acct.token
    response_id = make_response_id()
    enable_pro  = model in _PRO_IMAGE_MODELS
    _ws_mode_id = int(spec.mode_id)

    if stream:
        async def _sse_stream() -> AsyncGenerator[str, None]:
            success = False
            fail_exc: BaseException | None = None
            progress_map: dict[object, int] = {}
            completed_ids: set[object] = set()
            last_progress = -1
            try:
                async for ev in stream_images(
                    token, prompt,
                    aspect_ratio = aspect_ratio,
                    n            = n,
                    enable_nsfw  = enable_nsfw,
                    enable_pro   = enable_pro,
                ):
                    ev_type = ev.get("type")
                    if ev_type == "error":
                        raise UpstreamError(f"Image error: {ev.get('error', '')}")
                    if ev_type == "moderated":
                        logger.warning("image generation slot moderated: image_id={}", ev.get("image_id", "")[:8])
                        continue
                    if ev_type == "progress":
                        key = ev.get("image_id") or f"progress-{len(progress_map)}"
                        progress_map[key] = _clamp_progress(ev.get("progress") or 0)
                        aggregate = _compute_progress_percent(progress_map, n)
                        if chat_format and aggregate > last_progress:
                            last_progress = aggregate
                            reason = _progress_reason(
                                "图片",
                                aggregate,
                                completed=len(completed_ids),
                                total=n,
                            )
                            chunk = make_thinking_chunk(response_id, model, reason + "\n")
                            yield f"data: {orjson.dumps(chunk).decode()}\n\n"
                        continue
                    if not ev.get("is_final"):
                        continue
                    key = ev.get("image_id") or f"final-{len(completed_ids)}"
                    progress_map[key] = 100
                    completed_ids.add(key)
                    aggregate = _compute_progress_percent(progress_map, n)
                    if chat_format and aggregate > last_progress:
                        last_progress = aggregate
                        reason = _progress_reason("图片", aggregate, completed=len(completed_ids), total=n)
                        chunk = make_thinking_chunk(response_id, model, reason + "\n")
                        yield f"data: {orjson.dumps(chunk).decode()}\n\n"
                    image = await _resolve_image_output(
                        token=token,
                        url=ev.get("url", ""),
                        response_format=response_format,
                        blob_b64=ev.get("blob") or None,
                    )
                    content = _output_content(image, chat_format=chat_format)
                    chunk = make_stream_chunk(response_id, model, content)
                    yield f"data: {orjson.dumps(chunk).decode()}\n\n"

                final = make_stream_chunk(response_id, model, "", is_final=True)
                yield f"data: {orjson.dumps(final).decode()}\n\n"
                yield "data: [DONE]\n\n"
                success = True
            except BaseException as exc:
                fail_exc = exc
                raise
            finally:
                await _acct_dir.release(acct)
                # WS image gen has its own upstream rate limiting — skip quota tracking.
                # Still propagate auth failures so bad accounts get marked expired.
                if not success and fail_exc is not None:
                    kind = _feedback_kind(fail_exc)
                    if kind in (FeedbackKind.UNAUTHORIZED, FeedbackKind.FORBIDDEN):
                        await _acct_dir.feedback(token, kind, _ws_mode_id)

        return _sse_stream()

    # Non-streaming: collect all final images.
    finals: list[_ImageOutput] = []
    reasoning_updates: list[str] = []
    progress_map: dict[object, int] = {}
    completed_ids: set[object] = set()
    success = False
    fail_exc: BaseException | None = None
    try:
        async for ev in stream_images(
            token, prompt,
            aspect_ratio = aspect_ratio,
            n            = n,
            enable_nsfw  = enable_nsfw,
            enable_pro   = enable_pro,
        ):
            ev_type = ev.get("type")
            if ev_type == "error":
                raise UpstreamError(f"Image generation failed: {ev.get('error', 'unknown')}")
            if ev_type == "moderated":
                logger.warning("image generation slot moderated: image_id={}", ev.get("image_id", "")[:8])
                continue
            if ev_type == "progress":
                key = ev.get("image_id") or f"progress-{len(progress_map)}"
                progress_map[key] = _clamp_progress(ev.get("progress") or 0)
                if chat_format:
                    _append_reason_update(
                        reasoning_updates,
                        "图片",
                        _compute_progress_percent(progress_map, n),
                        completed=len(completed_ids),
                        total=n,
                    )
                continue
            if ev.get("is_final"):
                key = ev.get("image_id") or f"final-{len(completed_ids)}"
                progress_map[key] = 100
                completed_ids.add(key)
                if chat_format:
                    _append_reason_update(
                        reasoning_updates,
                        "图片",
                        _compute_progress_percent(progress_map, n),
                        completed=len(completed_ids),
                        total=n,
                    )
                image = await _resolve_image_output(
                    token=token,
                    url=ev.get("url", ""),
                    response_format=response_format,
                    blob_b64=ev.get("blob") or None,
                )
                finals.append(image)
        success = True
    except BaseException as exc:
        fail_exc = exc
        raise
    finally:
        await _acct_dir.release(acct)
        # WS image gen has its own upstream rate limiting — skip quota tracking.
        if not success and fail_exc is not None:
            kind = _feedback_kind(fail_exc)
            if kind in (FeedbackKind.UNAUTHORIZED, FeedbackKind.FORBIDDEN):
                await _acct_dir.feedback(token, kind, _ws_mode_id)

    if chat_format:
        content = "\n\n".join(image.markdown_value for image in finals)
        reasoning = "\n".join(reasoning_updates) if reasoning_updates else None
        return make_chat_response(
            model,
            content,
            prompt_content=prompt,
            response_id=response_id,
            reasoning_content=reasoning,
        )

    data = [
        {"b64_json": image.api_value}
        if _normalize_response_format(response_format) == "b64_json"
        else {"url": image.api_value}
        for image in finals
    ]
    return {"created": int(time.time()), "data": data}


# Public surface kept stable for route/adapters imports.
from .images_edit import edit  # noqa: E402

__all__ = ["edit", "generate", "resolve_aspect_ratio"]
