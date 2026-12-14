"""Streaming path for the Anthropic Messages API adapter."""


import asyncio
from typing import Any, AsyncGenerator


from app.platform.logging.logger import logger
from app.platform.errors import RateLimitError, UpstreamError
from app.platform.runtime.clock import now_s
from app.platform.tokens import estimate_prompt_tokens, estimate_tokens, estimate_tool_call_tokens
from app.control.model.enums import ModeId
from app.control.account.enums import FeedbackKind
from app.dataplane.reverse.protocol.xai_chat import classify_line, StreamAdapter

from app.products._chat_shared import (
    _fail_sync,
    _feedback_kind,
    _log_task_exception,
    _quota_sync,
    _should_retry_upstream,
    _stream_chat,
)
from app.products.openai.chat_media import _resolve_image
from app.products._account_selection import reserve_account
from app.products._stream_guard import enforce_stream_terminal
from app.products.openai._tool_sieve import ToolSieve


# ---------------------------------------------------------------------------
# ID helpers
# ---------------------------------------------------------------------------


from ._render import _sse


async def stream_messages(
    *,
    model: str,
    spec: Any,
    internal_message: str,
    files: list[str],
    tool_names: list[str],
    directory: Any,
    max_retries: int,
    retry_codes: frozenset[int],
    msg_id: str,
    timeout_s: float,
    emit_think: bool,
) -> AsyncGenerator[str, None]:
    """Yield Anthropic SSE events for one request, retrying as configured."""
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
        success = False
        _retry  = False
        fail_exc: BaseException | None = None
        adapter               = StreamAdapter()
        think_buf:  list[str] = []
        text_buf:   list[str] = []
        think_started         = False
        think_closed          = False
        text_started          = False
        sieve                 = ToolSieve(tool_names) if tool_names else None
        tool_calls_emitted    = False
        tool_output_tokens    = 0
        block_index           = 0  # tracks next content_block index
        collected_annotations: list[dict] = []

        try:
            try:
                # message_start
                yield _sse("message_start", {
                    "type": "message_start",
                    "message": {
                        "id":          msg_id,
                        "type":        "message",
                        "role":        "assistant",
                        "model":       model,
                        "content":     [],
                        "stop_reason": None,
                        "usage":       {"input_tokens": estimate_prompt_tokens(internal_message), "output_tokens": 0},
                    },
                })
                yield _sse("ping", {"type": "ping"})

                ended = False
                stream_completed = False
                yield ": heartbeat\n\n"
                async for line in _stream_chat(
                    token     = token,
                    mode_id   = ModeId(selected_mode_id),
                    message   = internal_message,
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

                        if ev.kind == "thinking" and emit_think and not think_closed:
                            if not think_started:
                                think_started = True
                                yield _sse("content_block_start", {
                                    "type":          "content_block_start",
                                    "index":         block_index,
                                    "content_block": {"type": "thinking", "thinking": ""},
                                })
                            think_buf.append(ev.content)
                            yield _sse("content_block_delta", {
                                "type":  "content_block_delta",
                                "index": block_index,
                                "delta": {"type": "thinking_delta", "thinking": ev.content},
                            })

                        elif ev.kind == "text":
                            # Close thinking block if open
                            if think_started and not think_closed:
                                think_closed = True
                                yield _sse("content_block_stop", {
                                    "type":  "content_block_stop",
                                    "index": block_index,
                                })
                                block_index += 1

                            # Feed through ToolSieve if tools active
                            if sieve is not None:
                                safe_text, calls = sieve.feed(ev.content)
                                if calls is not None:
                                    # Emit tool_use blocks
                                    for call in calls:
                                        yield _sse("content_block_start", {
                                            "type":  "content_block_start",
                                            "index": block_index,
                                            "content_block": {
                                                "type":  "tool_use",
                                                "id":    call.call_id,
                                                "name":  call.name,
                                                "input": {},
                                            },
                                        })
                                        yield _sse("content_block_delta", {
                                            "type":  "content_block_delta",
                                            "index": block_index,
                                            "delta": {
                                                "type":         "input_json_delta",
                                                "partial_json": call.arguments,
                                            },
                                        })
                                        yield _sse("content_block_stop", {
                                            "type":  "content_block_stop",
                                            "index": block_index,
                                        })
                                        block_index += 1
                                    tool_output_tokens = estimate_tool_call_tokens(calls)
                                    tool_calls_emitted = True
                                    stream_completed = True
                                    ended = True
                                    break
                                text_chunk = safe_text
                            else:
                                text_chunk = ev.content

                            if text_chunk:
                                if not text_started:
                                    text_started = True
                                    yield _sse("content_block_start", {
                                        "type":          "content_block_start",
                                        "index":         block_index,
                                        "content_block": {"type": "text", "text": ""},
                                    })
                                text_buf.append(text_chunk)
                                yield _sse("content_block_delta", {
                                    "type":  "content_block_delta",
                                    "index": block_index,
                                    "delta": {"type": "text_delta", "text": text_chunk},
                                })

                        elif ev.kind == "annotation" and ev.annotation_data:
                            collected_annotations.append(ev.annotation_data)

                        elif ev.kind == "soft_stop":
                            stream_completed = True
                            ended = True
                            break

                    if ended:
                        break

                enforce_stream_terminal(stream_completed, protocol="messages")

                # Flush sieve — incomplete XML at end of stream
                if sieve is not None and not tool_calls_emitted:
                    calls = sieve.flush()
                    if calls:
                        # Close text block if open
                        if text_started:
                            yield _sse("content_block_stop", {
                                "type":  "content_block_stop",
                                "index": block_index,
                            })
                            block_index += 1
                            text_started = False
                        for call in calls:
                            yield _sse("content_block_start", {
                                "type":  "content_block_start",
                                "index": block_index,
                                "content_block": {
                                    "type":  "tool_use",
                                    "id":    call.call_id,
                                    "name":  call.name,
                                    "input": {},
                                },
                            })
                            yield _sse("content_block_delta", {
                                "type":  "content_block_delta",
                                "index": block_index,
                                "delta": {
                                    "type":         "input_json_delta",
                                    "partial_json": call.arguments,
                                },
                            })
                            yield _sse("content_block_stop", {
                                "type":  "content_block_stop",
                                "index": block_index,
                            })
                            block_index += 1
                        tool_output_tokens = estimate_tool_call_tokens(calls)
                        tool_calls_emitted = True

                if tool_calls_emitted:
                    # 构建 tool_use 的 message_delta，注入搜索信源
                    tool_delta: dict = {"stop_reason": "tool_use", "stop_sequence": None}
                    sources = adapter.search_sources_list()
                    if sources:
                        tool_delta["search_sources"] = sources
                    yield _sse("message_delta", {
                        "type":  "message_delta",
                        "delta": tool_delta,
                        "usage": {"output_tokens": tool_output_tokens},
                    })
                    yield _sse("message_stop", {"type": "message_stop"})
                    yield "data: [DONE]\n\n"
                    success = True
                    logger.info("messages stream tool_calls: attempt={}/{} model={}",
                                attempt + 1, max_retries + 1, model)
                else:
                    # Resolve image attachments and references
                    for url, img_id in adapter.image_urls:
                        img_text = await _resolve_image(token, url, img_id)
                        if isinstance(img_text, str):
                            chunk = img_text + "\n"
                            text_buf.append(chunk)
                            if text_started:
                                yield _sse("content_block_delta", {
                                    "type":  "content_block_delta",
                                    "index": block_index,
                                    "delta": {"type": "text_delta", "text": chunk},
                                })

                    references = adapter.references_suffix()
                    if references:
                        text_buf.append(references)
                        if text_started:
                            yield _sse("content_block_delta", {
                                "type":  "content_block_delta",
                                "index": block_index,
                                "delta": {"type": "text_delta", "text": references},
                            })

                    # Close open blocks
                    if think_started and not think_closed:
                        yield _sse("content_block_stop", {
                            "type":  "content_block_stop",
                            "index": block_index,
                        })
                        block_index += 1

                    if text_started:
                        yield _sse("content_block_stop", {
                            "type":  "content_block_stop",
                            "index": block_index,
                        })

                    full_text  = "".join(text_buf)
                    full_think = "".join(think_buf)
                    out_tokens = estimate_tokens(full_text)
                    if full_think:
                        out_tokens += estimate_tokens(full_think)

                    # 构建 message_delta，注入结构化搜索信源和 annotations
                    msg_delta: dict = {"stop_reason": "end_turn", "stop_sequence": None}
                    sources = adapter.search_sources_list()
                    if sources:
                        msg_delta["search_sources"] = sources
                    if collected_annotations:
                        msg_delta["annotations"] = collected_annotations
                    yield _sse("message_delta", {
                        "type":  "message_delta",
                        "delta": msg_delta,
                        "usage": {"output_tokens": out_tokens},
                    })
                    yield _sse("message_stop", {"type": "message_stop"})
                    yield "data: [DONE]\n\n"
                    success = True
                    logger.info(
                        "messages stream completed: attempt={}/{} model={} text_len={} think_len={} images={}",
                        attempt + 1, max_retries + 1, model,
                        len(full_text), len(full_think), len(adapter.image_urls),
                    )

            except UpstreamError as exc:
                fail_exc = exc
                if _should_retry_upstream(exc, retry_codes) and attempt < max_retries:
                    _retry = True
                    logger.warning(
                        "messages stream retry: attempt={}/{} status={} token={}...",
                        attempt + 1, max_retries, exc.status, token[:8],
                    )
                else:
                    raise

        finally:
            await directory.release(acct)
            kind = (
                FeedbackKind.SUCCESS if success
                else _feedback_kind(fail_exc) if fail_exc
                else FeedbackKind.SERVER_ERROR
            )
            await directory.feedback(token, kind, selected_mode_id, now_s_val=now_s())
            if success:
                asyncio.create_task(_quota_sync(token, selected_mode_id)).add_done_callback(_log_task_exception)
            else:
                asyncio.create_task(_fail_sync(token, selected_mode_id, fail_exc)).add_done_callback(_log_task_exception)

        if success or not _retry:
            return
        excluded.append(token)


__all__ = ["stream_messages"]
