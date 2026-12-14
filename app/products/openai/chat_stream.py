"""Streaming chat completion path (SSE chunks → OpenAI stream chunks)."""

import asyncio
from typing import Any, AsyncGenerator

import orjson

from app.platform.logging.logger import logger
from app.platform.errors import RateLimitError, UpstreamError
from app.platform.runtime.clock import now_s
from app.control.proxy.models import ProxyLease
from app.control.model.cooldown import (
    ModelAdmission,
    admit_model,
    release_probe,
)
from app.control.model.registry import resolve as resolve_model
from app.control.model.enums import ModeId
from app.control.account.enums import FeedbackKind
from app.dataplane.reverse.protocol.xai_chat import (
    classify_line,
    StreamAdapter,
)
from ._format import (
    make_stream_chunk,
    make_thinking_chunk,
    make_tool_call_chunk,
    make_tool_call_done_chunk,
)
from ._tool_sieve import ToolSieve
from .chat_media import _resolve_image, _to_chat_annotations
from app.products._account_selection import reserve_account
from app.products._chat_shared import (
    _fail_sync,
    _feedback_kind,
    _log_task_exception,
    _quota_sync,
    _set_request_log_routing,
    _should_retry_upstream,
    _stream_chat,
    _upstream_body_excerpt,
)
from app.products._model_fallback import (
    note_model_failure,
    note_model_success,
)
from app.products._routing import RoutingSession
from app.products._stream_guard import enforce_stream_terminal


async def stream_completions(
    *,
    cfg: Any,
    model: str,
    message: str,
    files: list[str],
    tool_names: list[str],
    tool_overrides: dict | None,
    request_overrides: dict | None,
    max_attempts: int,
    max_retries: int,
    model_fallback_budget: int,
    retry_codes: frozenset[int],
    directory: Any,
    request_log_routing: dict[str, Any] | None,
    route_session: RoutingSession,
    response_id: str,
    timeout_s: float,
    proxy_lease: ProxyLease | None,
    force_token: str | None,
    emit_think: bool,
) -> AsyncGenerator[str, None]:
    """Yield OpenAI SSE lines for one chat request, retrying as configured."""
    excluded: list[str] = []
    account_retries = 0
    model_fallback_used = 0
    current_model = model
    for attempt in range(max_attempts):
        admission = admit_model(current_model)
        if admission is ModelAdmission.BLOCKED:
            previous_model = current_model
            fallback_model = route_session.next_model_fallback(
                status=429,
                reason="model_cooldown",
            )
            if fallback_model is None:
                raise RateLimitError(
                    f"Model {current_model!r} is cooling down and no fallback is available"
                )
            current_model = fallback_model
            model_fallback_used += 1
            logger.warning(
                "model recovery probe busy; fallback: from={} to={}",
                previous_model,
                current_model,
            )
            continue
        current_spec = resolve_model(current_model)
        if current_spec is None:
            if admission is ModelAdmission.PROBE:
                release_probe(current_model)
            raise RateLimitError(f"Model {current_model!r} is not available")
        acct, selected_mode_id = await reserve_account(
            directory,
            current_spec,
            now_s_override=now_s(),
            exclude_tokens=excluded or None,
            only_token=force_token,
        )
        if acct is None:
            if admission is ModelAdmission.PROBE:
                release_probe(current_model)
            raise RateLimitError("No available accounts for this model tier")

        token = acct.token
        _set_request_log_routing(
            request_log_routing,
            model=current_model,
            token=token,
            mode_id=selected_mode_id,
            pool_id=acct.pool_id,
        )
        route_session.begin_attempt(
            current_model,
            token=token,
            mode_id=selected_mode_id,
            pool_id=acct.pool_id,
        )
        success = False
        _retry = False
        fail_exc: BaseException | None = None
        adapter = StreamAdapter()
        collected_annotations: list[dict] = []
        stream_started = False

        try:
            try:
                ended = False
                stream_completed = False
                sieve = ToolSieve(tool_names)
                tool_calls_emitted = False
                stream_kwargs = {
                    "token": token,
                    "mode_id": ModeId(selected_mode_id),
                    "message": message,
                    "files": files,
                    "tool_overrides": tool_overrides,
                    "request_overrides": request_overrides,
                    "timeout_s": timeout_s,
                }
                if proxy_lease is not None:
                    stream_kwargs["proxy_lease"] = proxy_lease
                async for line in _stream_chat(**stream_kwargs):
                    event_type, data = classify_line(line)
                    if event_type == "done":
                        stream_completed = True
                        break
                    if event_type != "data" or not data:
                        continue
                    events = adapter.feed(data)
                    for ev in events:
                        if tool_calls_emitted:
                            break  # already sent [DONE], drop remaining events
                        if ev.kind == "text":
                            if tool_names:
                                safe_text, parsed_calls = sieve.feed(ev.content)
                                if safe_text:
                                    chunk = make_stream_chunk(
                                        response_id, current_model, safe_text
                                    )
                                    stream_started = True
                                    yield f"data: {orjson.dumps(chunk).decode()}\n\n"
                                if parsed_calls is not None:
                                    for i, tc in enumerate(parsed_calls):
                                        chunk = make_tool_call_chunk(
                                            response_id,
                                            current_model,
                                            i,
                                            tc.call_id,
                                            tc.name,
                                            tc.arguments,
                                            is_first=True,
                                        )
                                        stream_started = True
                                        yield f"data: {orjson.dumps(chunk).decode()}\n\n"
                                    done_chunk = make_tool_call_done_chunk(
                                        response_id, current_model
                                    )
                                    stream_started = True
                                    yield f"data: {orjson.dumps(done_chunk).decode()}\n\n"
                                    stream_started = True
                                    yield "data: [DONE]\n\n"
                                    tool_calls_emitted = True
                                    stream_completed = True
                                    success = True
                                    logger.info(
                                        "chat stream tool_calls: attempt={}/{} model={} call_count={}",
                                        attempt + 1,
                                        max_attempts,
                                        current_model,
                                        len(parsed_calls),
                                    )
                                    ended = True
                                    break  # stop processing remaining events in this batch
                            else:
                                chunk = make_stream_chunk(
                                    response_id, current_model, ev.content
                                )
                                stream_started = True
                                yield f"data: {orjson.dumps(chunk).decode()}\n\n"
                        elif ev.kind == "thinking" and emit_think:
                            chunk = make_thinking_chunk(
                                response_id, current_model, ev.content
                            )
                            stream_started = True
                            yield f"data: {orjson.dumps(chunk).decode()}\n\n"
                        elif ev.kind == "annotation" and ev.annotation_data:
                            collected_annotations.append(ev.annotation_data)
                        elif ev.kind == "soft_stop":
                            stream_completed = True
                            ended = True
                            break
                    if ended:
                        break

                enforce_stream_terminal(stream_completed, protocol="chat")

                if not tool_calls_emitted and tool_names:
                    # Stream ended — flush sieve for any buffered XML
                    flushed_calls = sieve.flush()
                    if flushed_calls:
                        for i, tc in enumerate(flushed_calls):
                            chunk = make_tool_call_chunk(
                                response_id,
                                current_model,
                                i,
                                tc.call_id,
                                tc.name,
                                tc.arguments,
                                is_first=True,
                            )
                            stream_started = True
                            yield f"data: {orjson.dumps(chunk).decode()}\n\n"
                        done_chunk = make_tool_call_done_chunk(
                            response_id, current_model
                        )
                        # 注入结构化搜索信源（tool_calls 场景）
                        sources = adapter.search_sources_list()
                        if sources:
                            done_chunk["search_sources"] = sources
                        stream_started = True
                        yield f"data: {orjson.dumps(done_chunk).decode()}\n\n"
                        stream_started = True
                        yield "data: [DONE]\n\n"
                        tool_calls_emitted = True
                        success = True
                        logger.info(
                            "chat stream tool_calls (flushed): model={} call_count={}",
                            current_model,
                            len(flushed_calls),
                        )

                if not tool_calls_emitted:
                    for url, img_id in adapter.image_urls:
                        img_text = await _resolve_image(token, url, img_id)
                        chunk = make_stream_chunk(
                            response_id, current_model, img_text + "\n"
                        )
                        stream_started = True
                        yield f"data: {orjson.dumps(chunk).decode()}\n\n"

                    references = adapter.references_suffix()
                    if references:
                        chunk = make_stream_chunk(
                            response_id, current_model, references
                        )
                        stream_started = True
                        yield f"data: {orjson.dumps(chunk).decode()}\n\n"

                    chat_anns = _to_chat_annotations(collected_annotations)
                    final = make_stream_chunk(
                        response_id,
                        current_model,
                        "",
                        is_final=True,
                        annotations=chat_anns or None,
                    )
                    # 注入结构化搜索信源到 chunk 根对象（避免 delta strict schema 拒绝）
                    sources = adapter.search_sources_list()
                    if sources:
                        final["search_sources"] = sources
                    stream_started = True
                    yield f"data: {orjson.dumps(final).decode()}\n\n"
                    stream_started = True
                    yield "data: [DONE]\n\n"
                    success = True
                    logger.info(
                        "chat stream completed: attempt={}/{} model={} image_count={}",
                        attempt + 1,
                        max_attempts,
                        current_model,
                        len(adapter.image_urls),
                    )

            except UpstreamError as exc:
                fail_exc = exc
                note_model_failure(
                    cfg,
                    current_model,
                    exc,
                    fallback_budget=model_fallback_budget,
                )
                if (
                    _should_retry_upstream(exc, retry_codes)
                    or (exc.status == 429 and model_fallback_budget > 0)
                ):
                    fallback_model = (
                        route_session.next_model_fallback(
                            status=exc.status,
                            reason="upstream_rate_limit",
                            stream_started=stream_started,
                        )
                        if exc.status == 429
                        else None
                    )
                    if exc.status == 429 and fallback_model is not None:
                        previous_model = current_model
                        current_model = fallback_model
                        model_fallback_used += 1
                        _retry = True
                        logger.warning(
                            "chat stream model fallback: from={} to={} status={} token={}...",
                            previous_model,
                            current_model,
                            exc.status,
                            token[:8],
                        )
                    elif (
                        _should_retry_upstream(exc, retry_codes)
                        and account_retries < max_retries
                        and not stream_started
                    ):
                        account_retries += 1
                        _retry = True
                        logger.warning(
                            "chat stream retry scheduled: attempt={}/{} status={} token={}...",
                            attempt + 1,
                            max_attempts,
                            exc.status,
                            token[:8],
                        )
                else:
                    logger.warning(
                        "chat stream upstream failed: attempt={}/{} model={} status={} body={}",
                        attempt + 1,
                        max_attempts,
                        current_model,
                        exc.status,
                        _upstream_body_excerpt(exc),
                    )
                    raise
                if not _retry:
                    raise

        finally:
            await directory.release(acct)
            kind = (
                FeedbackKind.SUCCESS
                if success
                else _feedback_kind(fail_exc)
                if fail_exc
                else FeedbackKind.SERVER_ERROR
            )
            await directory.feedback(
                token, kind, selected_mode_id, now_s_val=now_s()
            )
            if success:
                route_session.record_success()
            elif _retry and current_model == route_session.current_model:
                route_session.record_account_retry(
                    status=getattr(fail_exc, "status", None),
                )
            else:
                route_session.record_failure(
                    status=getattr(fail_exc, "status", None),
                )
            if success:
                asyncio.create_task(
                    _quota_sync(token, selected_mode_id)
                ).add_done_callback(_log_task_exception)
            else:
                asyncio.create_task(
                    _fail_sync(token, selected_mode_id, fail_exc)
                ).add_done_callback(_log_task_exception)
            if success:
                note_model_success(current_model)
            elif not (
                isinstance(fail_exc, UpstreamError)
                and fail_exc.status == 429
            ):
                release_probe(current_model)

        if success or not _retry:
            return
        excluded.append(token)



__all__ = ["stream_completions"]
