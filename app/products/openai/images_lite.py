"""grok-imagine-image-lite (batch/imagine) generation path."""

import asyncio
import time
from typing import AsyncGenerator, Awaitable, Callable
import orjson
from app.platform.logging.logger import logger
from app.platform.config.snapshot import get_config
from app.platform.errors import RateLimitError, UpstreamError
from app.platform.runtime.clock import now_s
from app.control.model.enums import ModeId
from app.control.model.spec import ModelSpec
from app.control.account.enums import FeedbackKind
from app.dataplane.reverse.protocol.xai_chat import (
    StreamAdapter,
    build_chat_payload,
    classify_line,
)
from app.dataplane.proxy import get_proxy_runtime
from app.dataplane.proxy.adapters.headers import build_http_headers
from app.dataplane.proxy.adapters.session import ResettableSession, build_session_kwargs
from app.dataplane.reverse.runtime.endpoint_table import CHAT
from ._format import (
    make_chat_response,
    make_response_id,
    make_stream_chunk,
    make_thinking_chunk,
)
from app.products._chat_shared import (
    _configured_retry_codes,
    _fail_sync,
    _feedback_kind,
    _log_task_exception,
    _quota_sync,
    _should_retry_upstream,
)
from app.products._account_selection import selection_max_retries

from .images_common import _ImageOutput, _normalize_response_format, _output_content, _resolve_image_output


def _clamp_progress(value: int) -> int:
    return max(0, min(100, int(value)))


def _compute_progress_percent(progress_map: dict[object, int], total: int) -> int:
    if total <= 0:
        return 100
    if not progress_map:
        return 0
    values = sorted((_clamp_progress(value) for value in progress_map.values()), reverse=True)[:total]
    return _clamp_progress(sum(values) // total)


def _progress_reason(label: str, progress: int, *, completed: int | None = None, total: int | None = None) -> str:
    reason = f"{label}正在生成 {progress}%"
    if completed is not None and total is not None and total > 0:
        reason += f" ({completed}/{total})"
    return reason


def _progress_reason_delta(
    label: str,
    progress: int,
    *,
    completed: int | None = None,
    total: int | None = None,
) -> str:
    return _progress_reason(
        label,
        progress,
        completed=completed,
        total=total,
    ) + "\n"


def _append_reason_update(
    updates: list[str],
    label: str,
    progress: int,
    *,
    completed: int | None = None,
    total: int | None = None,
) -> None:
    reason = _progress_reason(label, progress, completed=completed, total=total)
    if not updates or updates[-1] != reason:
        updates.append(reason)


def _completed_items(progress_map: dict[object, int]) -> int:
    return sum(1 for value in progress_map.values() if _clamp_progress(value) >= 100)


async def _lite_progress_updates(
    *,
    idx: int,
    progress: int,
    total: int,
    progress_map: dict[int, int],
    updates: list[str],
    enabled: bool,
) -> None:
    progress_map[idx] = _clamp_progress(progress)
    if enabled:
        _append_reason_update(
            updates,
            "图片",
            _compute_progress_percent(progress_map, total),
            completed=_completed_items(progress_map),
            total=total,
        )


async def _generate_lite(
    *,
    spec:            ModelSpec,
    prompt:          str,
    n:               int,
    response_format: str,
    stream:          bool,
    chat_format:     bool,
) -> dict | AsyncGenerator[str, None]:
    """Generate images via the chat endpoint (Aurora model path).

    Does not support aspect ratio or quality control.  It uses fast quota.
    """
    response_id = make_response_id()
    cfg         = get_config()
    timeout_s   = cfg.get_float("chat.timeout", 120.0)
    logger.debug("lite image fan-out started: request_count={} mode={}", n, spec.mode_id.name.lower())

    if stream:
        async def _sse_stream() -> AsyncGenerator[str, None]:
            progress_map: dict[int, int] = {}
            last_progress = -1
            queue: asyncio.Queue[tuple[int, int]] = asyncio.Queue()

            async def _progress(idx: int, progress: int) -> None:
                progress_map[idx] = _clamp_progress(progress)
                await queue.put((
                    _compute_progress_percent(progress_map, n),
                    _completed_items(progress_map),
                ))

            task = asyncio.create_task(
                _run_lite_batch(
                    spec=spec,
                    prompt=prompt,
                    n=n,
                    timeout_s=timeout_s,
                    response_format=response_format,
                    progress_cb=_progress,
                )
            )

            while not task.done() or not queue.empty():
                try:
                    aggregate, completed = await asyncio.wait_for(queue.get(), timeout=0.1)
                except asyncio.TimeoutError:
                    continue
                if chat_format and aggregate > last_progress:
                    last_progress = aggregate
                    chunk = make_thinking_chunk(
                        response_id,
                        spec.model_name,
                        _progress_reason_delta(
                            "图片",
                            aggregate,
                            completed=completed,
                            total=n,
                        ),
                    )
                    yield f"data: {orjson.dumps(chunk).decode()}\n\n"

            images = await task
            for image in images:
                chunk = make_stream_chunk(
                    response_id,
                    spec.model_name,
                    _output_content(image, chat_format=chat_format),
                )
                yield f"data: {orjson.dumps(chunk).decode()}\n\n"

            final = make_stream_chunk(response_id, spec.model_name, "", is_final=True)
            yield f"data: {orjson.dumps(final).decode()}\n\n"
            yield "data: [DONE]\n\n"

        return _sse_stream()

    reasoning_updates: list[str] = []
    progress_map: dict[int, int] = {}
    images = await _run_lite_batch(
        spec=spec,
        prompt=prompt,
        n=n,
        timeout_s=timeout_s,
        response_format=response_format,
        progress_cb=lambda idx, progress: _lite_progress_updates(
            idx=idx,
            progress=progress,
            total=n,
            progress_map=progress_map,
            updates=reasoning_updates,
            enabled=chat_format,
        ),
    )
    if chat_format:
        content = "\n\n".join(image.markdown_value for image in images)
        reasoning = "\n".join(reasoning_updates) if reasoning_updates else None
        return make_chat_response(
            spec.model_name,
            content,
            prompt_content=prompt,
            response_id=response_id,
            reasoning_content=reasoning,
        )

    return {
        "created": int(time.time()),
        "data": [
            {"b64_json": image.api_value}
            if _normalize_response_format(response_format) == "b64_json"
            else {"url": image.api_value}
            for image in images
        ],
    }


async def _stream_lite_generate(
    token:       str,
    message:     str,
    mode_id:     ModeId,
    *,
    timeout_s: float = 120.0,
) -> AsyncGenerator[str, None]:
    proxy   = await get_proxy_runtime()
    lease   = await proxy.acquire()
    payload = build_chat_payload(
        message           = f"Drawing: {message}",
        mode_id           = mode_id,
        file_attachments  = [],
        request_overrides = {"imageGenerationCount": 2},
    )
    headers = build_http_headers(token, lease=lease)
    kwargs  = build_session_kwargs(lease=lease)

    async with ResettableSession(**kwargs) as session:
        response = await session.post(
            CHAT,
            headers = headers,
            data    = orjson.dumps(payload),
            timeout = timeout_s,
            stream  = True,
        )
        if response.status_code != 200:
            body = response.content.decode("utf-8", "replace")[:300]
            raise UpstreamError(
                f"Image-generation upstream returned {response.status_code}",
                status = response.status_code,
                body   = body,
            )
        async for line in response.aiter_lines():
            yield line


async def _run_lite_request(
    *,
    spec:      ModelSpec,
    prompt:    str,
    timeout_s: float,
    response_format: str,
    progress_cb: Callable[[int], Awaitable[None]] | None = None,
) -> _ImageOutput:
    from app.dataplane.account import _directory as _acct_dir

    if _acct_dir is None:
        raise RateLimitError("Account directory not initialised")

    max_retries = selection_max_retries()
    retry_codes = _configured_retry_codes(get_config())
    excluded: list[str] = []

    for attempt in range(max_retries + 1):
        acct = await _acct_dir.reserve(
            pool_candidates=spec.pool_candidates(),
            mode_id=int(spec.mode_id),
            now_s_override=now_s(),
            exclude_tokens=excluded or None,
        )
        if acct is None:
            raise RateLimitError("No available accounts for image generation")

        token = acct.token
        adapter = StreamAdapter()
        success = False
        retry = False
        fail_exc: BaseException | None = None

        try:
            async for line in _stream_lite_generate(
                token,
                prompt,
                spec.mode_id,
                timeout_s=timeout_s,
            ):
                ev_type, data = classify_line(line)
                if ev_type == "done":
                    break
                if ev_type != "data" or not data:
                    continue
                for ev in adapter.feed(data):
                    if ev.kind == "image_progress":
                        if progress_cb is not None:
                            try:
                                await progress_cb(_clamp_progress(int(ev.content or "0")))
                            except ValueError:
                                pass
                    if ev.kind == "image" and ev.content:
                        if progress_cb is not None:
                            await progress_cb(100)
                        image = await _resolve_image_output(
                            token=token,
                            url=ev.content,
                            response_format=response_format,
                        )
                        success = True
                        return image
            raise UpstreamError("Image generation returned no images")
        except UpstreamError as exc:
            fail_exc = exc
            if _should_retry_upstream(exc, retry_codes) and attempt < max_retries:
                retry = True
                logger.warning(
                    "lite image retry scheduled: attempt={}/{} status={} token={}...",
                    attempt + 1,
                    max_retries,
                    exc.status,
                    token[:8],
                )
            else:
                raise
        except BaseException as exc:
            fail_exc = exc
            raise
        finally:
            await _acct_dir.release(acct)
            kind = (
                FeedbackKind.SUCCESS
                if success
                else _feedback_kind(fail_exc)
                if fail_exc
                else FeedbackKind.SERVER_ERROR
            )
            await _acct_dir.feedback(token, kind, int(spec.mode_id))
            if success:
                asyncio.create_task(
                    _quota_sync(token, int(spec.mode_id))
                ).add_done_callback(_log_task_exception)
            else:
                asyncio.create_task(
                    _fail_sync(token, int(spec.mode_id), fail_exc)
                ).add_done_callback(_log_task_exception)

        if retry:
            excluded.append(token)
            continue

    raise RateLimitError("No available accounts for image generation")


async def _run_lite_batch(
    *,
    spec:      ModelSpec,
    prompt:    str,
    n: int,
    timeout_s: float,
    response_format: str,
    progress_cb: Callable[[int, int], Awaitable[None]] | None = None,
) -> list[_ImageOutput]:
    results: list[_ImageOutput | None] = [None] * n

    async def _runner(idx: int) -> None:
        results[idx] = await _run_lite_request(
            spec=spec,
            prompt=prompt,
            timeout_s=timeout_s,
            response_format=response_format,
            progress_cb=None if progress_cb is None else lambda progress: progress_cb(idx, progress),
        )

    async with asyncio.TaskGroup() as tg:
        for idx in range(n):
            tg.create_task(_runner(idx), name=f"lite-image-{idx}")

    return [result for result in results if result is not None]
