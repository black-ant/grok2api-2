"""Streaming path for /v1/responses (SSE events)."""

import asyncio
from typing import Any, AsyncGenerator

from app.platform.logging.logger import logger
from app.platform.errors import RateLimitError, UpstreamError
from app.platform.runtime.clock import now_s
from app.platform.tokens import estimate_prompt_tokens, estimate_tokens, estimate_tool_call_tokens
from app.control.model.enums import ModeId
from app.control.account.enums import FeedbackKind
from app.dataplane.reverse.protocol.xai_chat import classify_line, StreamAdapter
from app.products._account_selection import reserve_account
from app.products._stream_guard import enforce_stream_terminal
from app.products._routing import RoutingSession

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
from .chat_media import _resolve_image
from .responses_fc import _build_fc_items, _emit_fc_events
from ._format import (
    build_resp_usage, make_resp_object, format_sse,
)
from ._tool_sieve import ToolSieve


# ---------------------------------------------------------------------------
# Tool format normalisation
# ---------------------------------------------------------------------------



async def stream_events(
    *,
    model: str,
    spec: Any,
    message: str,
    files: list[str],
    tool_names: list[str],
    directory: Any,
    max_retries: int,
    retry_codes: frozenset[int],
    response_id: str,
    reasoning_id: str,
    message_id: str,
    timeout_s: float,
    request_log_routing: dict[str, Any] | None,
    route_session: RoutingSession,
    emit_think: bool,
) -> AsyncGenerator[str, None]:
    """Yield Responses-API SSE events for one request, retrying as configured."""
    excluded: list[str] = []
    for attempt in range(max_retries + 1):
        acct, selected_mode_id = await reserve_account(
            directory,
            spec,
            now_s_override=now_s(),
            exclude_tokens=excluded or None,
        )
        if acct is None:
            raise RateLimitError("No available accounts for this model tier")

        token   = acct.token
        _set_request_log_routing(
            request_log_routing,
            model=model,
            token=token,
            mode_id=selected_mode_id,
            pool_id=acct.pool_id,
        )
        route_session.begin_attempt(
            model,
            token=token,
            mode_id=selected_mode_id,
            pool_id=acct.pool_id,
        )
        success = False
        _retry  = False
        fail_exc: BaseException | None = None
        adapter           = StreamAdapter()
        think_buf:  list[str] = []
        text_buf:   list[str] = []
        reasoning_started   = False
        reasoning_closed    = False
        message_started     = False
        sieve               = ToolSieve(tool_names) if tool_names else None
        tool_calls_emitted  = False
        detected_fc_items: list[dict] = []
        collected_annotations: list[dict] = []

        try:
            try:
                yield format_sse("response.created", {
                    "type":     "response.created",
                    "response": make_resp_object(response_id, model, "in_progress", []),
                })

                ended = False
                stream_completed = False
                yield ": heartbeat\n\n"
                async for line in _stream_chat(
                    token     = token,
                    mode_id   = ModeId(selected_mode_id),
                    message   = message,
                    files     = files,
                    timeout_s = timeout_s,
                ):
                    if tool_calls_emitted:
                        break

                    event_type, data = classify_line(line)
                    if event_type == "done":
                        stream_completed = True
                        break
                    if event_type != "data" or not data:
                        continue

                    for ev in adapter.feed(data):

                        if ev.kind == "thinking" and emit_think and not reasoning_closed:
                            if not reasoning_started:
                                reasoning_started = True
                                yield format_sse("response.output_item.added", {
                                    "type":         "response.output_item.added",
                                    "output_index": 0,
                                    "item":         {
                                        "id": reasoning_id, "type": "reasoning",
                                        "summary": [], "status": "in_progress",
                                    },
                                })
                                yield format_sse("response.reasoning_summary_part.added", {
                                    "type":          "response.reasoning_summary_part.added",
                                    "item_id":       reasoning_id,
                                    "output_index":  0,
                                    "summary_index": 0,
                                    "part":          {"type": "summary_text", "text": ""},
                                })
                            think_buf.append(ev.content)
                            yield format_sse("response.reasoning_summary_text.delta", {
                                "type":          "response.reasoning_summary_text.delta",
                                "item_id":       reasoning_id,
                                "output_index":  0,
                                "summary_index": 0,
                                "delta":         ev.content,
                            })

                        elif ev.kind == "text":
                            if reasoning_started and not reasoning_closed:
                                reasoning_closed = True
                                full_think = "".join(think_buf)
                                yield format_sse("response.reasoning_summary_text.done", {
                                    "type":          "response.reasoning_summary_text.done",
                                    "item_id":       reasoning_id,
                                    "output_index":  0,
                                    "summary_index": 0,
                                    "text":          full_think,
                                })
                                yield format_sse("response.reasoning_summary_part.done", {
                                    "type":          "response.reasoning_summary_part.done",
                                    "item_id":       reasoning_id,
                                    "output_index":  0,
                                    "summary_index": 0,
                                    "part":          {"type": "summary_text", "text": full_think},
                                })
                                yield format_sse("response.output_item.done", {
                                    "type":         "response.output_item.done",
                                    "output_index": 0,
                                    "item":         {
                                        "id":      reasoning_id,
                                        "type":    "reasoning",
                                        "summary": [{"type": "summary_text", "text": full_think}],
                                        "status":  "completed",
                                    },
                                })

                            # Feed through ToolSieve if tools are active
                            if sieve is not None:
                                safe_text, calls = sieve.feed(ev.content)
                                if calls is not None:
                                    fc_items = _build_fc_items(calls)
                                    detected_fc_items = fc_items
                                    base_idx = 1 if reasoning_started else 0
                                    async for evt in _emit_fc_events(fc_items, base_idx):
                                        yield evt
                                    tool_calls_emitted = True
                                    stream_completed = True
                                    ended = True
                                    break
                                text_chunk = safe_text
                            else:
                                text_chunk = ev.content

                            if text_chunk:
                                msg_idx = 1 if reasoning_started else 0
                                if not message_started:
                                    message_started = True
                                    yield format_sse("response.output_item.added", {
                                        "type":         "response.output_item.added",
                                        "output_index": msg_idx,
                                        "item":         {
                                            "id": message_id, "type": "message",
                                            "role": "assistant", "content": [], "status": "in_progress",
                                        },
                                    })
                                    yield format_sse("response.content_part.added", {
                                        "type":          "response.content_part.added",
                                        "item_id":       message_id,
                                        "output_index":  msg_idx,
                                        "content_index": 0,
                                        "part":          {"type": "output_text", "text": "", "annotations": []},
                                    })

                                text_buf.append(text_chunk)
                                yield format_sse("response.output_text.delta", {
                                    "type":          "response.output_text.delta",
                                    "item_id":       message_id,
                                    "output_index":  msg_idx,
                                    "content_index": 0,
                                    "delta":         text_chunk,
                                })

                        elif ev.kind == "annotation" and ev.annotation_data:
                            if message_started:
                                collected_annotations.append(ev.annotation_data)
                                msg_idx = 1 if reasoning_started else 0
                                yield format_sse("response.output_text.annotation.added", {
                                    "type":             "response.output_text.annotation.added",
                                    "item_id":          message_id,
                                    "output_index":     msg_idx,
                                    "content_index":    0,
                                    "annotation_index": len(collected_annotations) - 1,
                                    "annotation":       ev.annotation_data,
                                })

                        elif ev.kind == "soft_stop":
                            stream_completed = True
                            ended = True
                            break

                    if ended:
                        break

                enforce_stream_terminal(stream_completed, protocol="responses")

                # Flush sieve after stream ends (incomplete XML at end of stream)
                if sieve is not None and not tool_calls_emitted:
                    calls = sieve.flush()
                    if calls:
                        fc_items = _build_fc_items(calls)
                        detected_fc_items = fc_items
                        base_idx = 1 if reasoning_started else 0
                        async for evt in _emit_fc_events(fc_items, base_idx):
                            yield evt
                        tool_calls_emitted = True

                if tool_calls_emitted:
                    # Build output with function_call items only
                    full_think = "".join(think_buf)
                    output: list[dict] = []
                    if reasoning_started and full_think:
                        output.append({
                            "id":      reasoning_id,
                            "type":    "reasoning",
                            "summary": [{"type": "summary_text", "text": full_think}],
                            "status":  "completed",
                        })
                    output.extend(detected_fc_items)
                    pt = estimate_prompt_tokens(message)
                    ct = estimate_tool_call_tokens(detected_fc_items)
                    rt = estimate_tokens(full_think) if full_think else 0
                    yield format_sse("response.completed", {
                        "type":     "response.completed",
                        "response": make_resp_object(
                            response_id, model, "completed", output,
                            build_resp_usage(pt, ct + rt, rt),
                        ),
                    })
                    yield "data: [DONE]\n\n"
                    success = True
                    logger.info("responses stream tool_calls: attempt={}/{} model={}",
                                attempt + 1, max_retries + 1, model)
                else:
                    # Normal text path
                    msg_idx = 1 if reasoning_started else 0
                    for url, img_id in adapter.image_urls:
                        img_text = await _resolve_image(token, url, img_id)
                        img_md   = img_text + "\n"
                        text_buf.append(img_md)
                        if message_started:
                            yield format_sse("response.output_text.delta", {
                                "type":          "response.output_text.delta",
                                "item_id":       message_id,
                                "output_index":  msg_idx,
                                "content_index": 0,
                                "delta":         img_md,
                            })

                    references = adapter.references_suffix()
                    if references:
                        text_buf.append(references)
                        if message_started:
                            yield format_sse("response.output_text.delta", {
                                "type":          "response.output_text.delta",
                                "item_id":       message_id,
                                "output_index":  msg_idx,
                                "content_index": 0,
                                "delta":         references,
                            })

                    full_text = "".join(text_buf)
                    if message_started:
                        yield format_sse("response.output_text.done", {
                            "type":          "response.output_text.done",
                            "item_id":       message_id,
                            "output_index":  msg_idx,
                            "content_index": 0,
                            "text":          full_text,
                        })
                        yield format_sse("response.content_part.done", {
                            "type":          "response.content_part.done",
                            "item_id":       message_id,
                            "output_index":  msg_idx,
                            "content_index": 0,
                            "part":          {"type": "output_text", "text": full_text, "annotations": collected_annotations},
                        })
                        # 构建 message item（流式 output_item.done + response.completed 共用）
                        sources = adapter.search_sources_list()
                        msg_item: dict = {
                            "id":      message_id,
                            "type":    "message",
                            "role":    "assistant",
                            "content": [{"type": "output_text", "text": full_text, "annotations": collected_annotations}],
                            "status":  "completed",
                        }
                        if sources:
                            msg_item["search_sources"] = sources
                        yield format_sse("response.output_item.done", {
                            "type":         "response.output_item.done",
                            "output_index": msg_idx,
                            "item":         msg_item,
                        })

                    full_think = "".join(think_buf)
                    output = []
                    if reasoning_started and full_think:
                        output.append({
                            "id":      reasoning_id,
                            "type":    "reasoning",
                            "summary": [{"type": "summary_text", "text": full_think}],
                            "status":  "completed",
                        })
                    # 复用 msg_item（message_started 时已构建）；未启动时重新构建
                    if not message_started:
                        msg_item = {
                            "id":      message_id,
                            "type":    "message",
                            "role":    "assistant",
                            "content": [{"type": "output_text", "text": full_text, "annotations": adapter.annotations_list()}],
                            "status":  "completed",
                        }
                        sources = adapter.search_sources_list()
                        if sources:
                            msg_item["search_sources"] = sources
                    output.append(msg_item)

                    pt  = estimate_prompt_tokens(message)
                    ct  = estimate_tokens(full_text)
                    rt  = estimate_tokens(full_think) if full_think else 0
                    yield format_sse("response.completed", {
                        "type":     "response.completed",
                        "response": make_resp_object(
                            response_id, model, "completed", output,
                            build_resp_usage(pt, ct + rt, rt),
                        ),
                    })
                    yield "data: [DONE]\n\n"
                    success = True
                    logger.info("responses stream completed: attempt={}/{} model={} text_len={} reasoning_len={} image_count={}",
                                attempt + 1, max_retries + 1, model,
                                len(full_text), len(full_think), len(adapter.image_urls))

            except UpstreamError as exc:
                fail_exc = exc
                if _should_retry_upstream(exc, retry_codes) and attempt < max_retries:
                    _retry = True
                    logger.warning("responses stream retry scheduled: attempt={}/{} status={} token={}...",
                                   attempt + 1, max_retries, exc.status, token[:8])
                else:
                    logger.warning(
                        "responses stream upstream failed: attempt={}/{} model={} status={} body={}",
                        attempt + 1,
                        max_retries + 1,
                        model,
                        exc.status,
                        _upstream_body_excerpt(exc),
                    )
                    raise

        finally:
            await directory.release(acct)
            kind = FeedbackKind.SUCCESS if success else _feedback_kind(fail_exc) if fail_exc else FeedbackKind.SERVER_ERROR
            await directory.feedback(token, kind, selected_mode_id, now_s_val=now_s())
            if success:
                route_session.record_success()
            elif _retry:
                route_session.record_account_retry(
                    status=getattr(fail_exc, "status", None),
                )
            else:
                route_session.record_failure(
                    status=getattr(fail_exc, "status", None),
                )
            if success:
                asyncio.create_task(_quota_sync(token, selected_mode_id)).add_done_callback(_log_task_exception)
            else:
                asyncio.create_task(_fail_sync(token, selected_mode_id, fail_exc)).add_done_callback(_log_task_exception)

        if success or not _retry:
            return
        excluded.append(token)


__all__ = ["stream_events"]
