"""Non-streaming path for /v1/responses."""

import asyncio
from typing import Any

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
from .responses_fc import _build_fc_items
from ._format import (
    build_resp_usage, make_resp_object,
)
from app.dataplane.reverse.protocol.tool_parser import parse_tool_calls


# ---------------------------------------------------------------------------
# Tool format normalisation
# ---------------------------------------------------------------------------



async def once_response(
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
) -> dict:
    """Run one non-streaming Responses request and build the response object."""
    excluded: list[str] = []
    token    = ""
    adapter  = StreamAdapter()
    for attempt in range(max_retries + 1):
        acct, selected_mode_id = await reserve_account(
            directory,
            spec,
            now_s_override=now_s(),
            exclude_tokens=excluded or None,
        )
        if acct is None:
            raise RateLimitError("No available accounts for this model tier")

        token    = acct.token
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
        success  = False
        _retry   = False
        fail_exc: BaseException | None = None
        adapter  = StreamAdapter()   # fresh adapter per attempt

        try:
            try:
                stream_completed = False
                async for line in _stream_chat(
                    token     = token,
                    mode_id   = ModeId(selected_mode_id),
                    message   = message,
                    files     = files,
                    timeout_s = timeout_s,
                ):
                    event_type, data = classify_line(line)
                    if event_type == "done":
                        stream_completed = True
                        break
                    if event_type != "data" or not data:
                        continue
                    ended = False
                    for ev in adapter.feed(data):
                        if ev.kind == "soft_stop":
                            stream_completed = True
                            ended = True
                            break
                    if ended:
                        break
                enforce_stream_terminal(stream_completed, protocol="responses")
                success = True

            except UpstreamError as exc:
                fail_exc = exc
                if _should_retry_upstream(exc, retry_codes) and attempt < max_retries:
                    _retry = True
                    logger.warning("responses retry scheduled: attempt={}/{} status={} token={}...",
                                   attempt + 1, max_retries, exc.status, token[:8])
                else:
                    logger.warning(
                        "responses upstream failed: attempt={}/{} model={} status={} body={}",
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
            await directory.feedback(token, kind, selected_mode_id)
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
            break
        excluded.append(token)

    full_text = "".join(adapter.text_buf)
    if adapter.image_urls:
        img_texts = await asyncio.gather(
            *[_resolve_image(token, url, img_id) for url, img_id in adapter.image_urls],
            return_exceptions=True,
        )
        for img_text in img_texts:
            if isinstance(img_text, BaseException):
                logger.warning("responses image resolve failed: error={}", img_text)
            elif isinstance(img_text, str):
                if full_text:
                    full_text += "\n\n"
                full_text += img_text
    references = adapter.references_suffix()
    if references:
        full_text += references

    full_think = ("".join(adapter.thinking_buf) or "") if emit_think else ""

    # Check for tool calls in the accumulated text
    if tool_names:
        tc_result = parse_tool_calls(full_text, tool_names)
        if tc_result.calls:
            output: list[dict] = []
            if full_think:
                output.append({
                    "id":      reasoning_id,
                    "type":    "reasoning",
                    "summary": [{"type": "summary_text", "text": full_think}],
                    "status":  "completed",
                })
            output.extend(_build_fc_items(tc_result.calls))
            pt = estimate_prompt_tokens(message)
            ct = estimate_tool_call_tokens(tc_result.calls)
            rt = estimate_tokens(full_think) if full_think else 0
            logger.info("responses tool_calls: model={} calls={}", model, len(tc_result.calls))
            return make_resp_object(
                response_id, model, "completed", output,
                build_resp_usage(pt, ct + rt, rt),
            )

    logger.info("responses request completed: model={} text_len={} reasoning_len={} image_count={}",
                model, len(full_text), len(full_think), len(adapter.image_urls))

    output = []
    if full_think:
        output.append({
            "id":      reasoning_id,
            "type":    "reasoning",
            "summary": [{"type": "summary_text", "text": full_think}],
            "status":  "completed",
        })
    msg_item: dict = {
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

    pt = estimate_prompt_tokens(message)
    ct = estimate_tokens(full_text)
    rt = estimate_tokens(full_think) if full_think else 0
    return make_resp_object(
        response_id, model, "completed", output,
        build_resp_usage(pt, ct + rt, rt),
    )


__all__ = ["once_response"]
