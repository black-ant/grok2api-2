"""Non-streaming path for the Anthropic Messages API adapter."""


import asyncio
from typing import Any

import orjson

from app.platform.logging.logger import logger
from app.platform.errors import RateLimitError, UpstreamError
from app.platform.runtime.clock import now_s
from app.platform.tokens import estimate_prompt_tokens, estimate_tokens, estimate_tool_call_tokens
from app.control.model.enums import ModeId
from app.control.model.cooldown import release_probe
from app.control.account.enums import FeedbackKind
from app.dataplane.reverse.protocol.xai_chat import classify_line, StreamAdapter
from app.dataplane.reverse.protocol.tool_parser import parse_tool_calls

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
from app.products._model_fallback import note_model_failure, note_model_success


# ---------------------------------------------------------------------------
# ID helpers
# ---------------------------------------------------------------------------


from ._render import _build_message_response


async def once_message(
    *,
    cfg: Any,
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
) -> dict:
    """Run one non-streaming request and build the Anthropic message body."""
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
        success  = False
        _retry   = False
        fail_exc: BaseException | None = None
        adapter  = StreamAdapter()

        try:
            try:
                ended = False
                stream_completed = False
                async for line in _stream_chat(
                    token     = token,
                    mode_id   = ModeId(selected_mode_id),
                    message   = internal_message,
                    files     = files,
                    timeout_s = timeout_s,
                ):
                    event_type, data = classify_line(line)
                    if event_type == "done":
                        stream_completed = True
                        break
                    if event_type != "data" or not data:
                        continue
                    for ev in adapter.feed(data):
                        if ev.kind == "soft_stop":
                            stream_completed = True
                            ended = True
                            break
                    if ended:
                        break
                enforce_stream_terminal(stream_completed, protocol="messages")
                success = True

            except UpstreamError as exc:
                fail_exc = exc
                note_model_failure(cfg, model, exc)
                if _should_retry_upstream(exc, retry_codes) and attempt < max_retries:
                    _retry = True
                    logger.warning(
                        "messages retry: attempt={}/{} status={} token={}...",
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
            if success:
                note_model_success(model)
            elif not (
                isinstance(fail_exc, UpstreamError)
                and fail_exc.status == 429
            ):
                release_probe(model)

        if success or not _retry:
            break
        excluded.append(token)

    full_text = "".join(adapter.text_buf)

    # Resolve image attachments
    if adapter.image_urls:
        img_texts = await asyncio.gather(
            *[_resolve_image(token, url, img_id) for url, img_id in adapter.image_urls],
            return_exceptions=True,
        )
        for img_text in img_texts:
            if isinstance(img_text, BaseException):
                logger.warning("messages image resolve failed: error={}", img_text)
            elif isinstance(img_text, str):
                full_text = (full_text + "\n\n" if full_text else "") + img_text

    references = adapter.references_suffix()
    if references:
        full_text += references

    full_think = ("".join(adapter.thinking_buf) or "") if emit_think else ""

    in_tokens  = estimate_prompt_tokens(internal_message)
    out_tokens = estimate_tokens(full_text)
    if full_think:
        out_tokens += estimate_tokens(full_think)

    # Check for tool calls
    if tool_names:
        tc_result = parse_tool_calls(full_text, tool_names)
        if tc_result.calls:
            content: list[dict] = []
            for call in tc_result.calls:
                try:
                    parsed_input = orjson.loads(call.arguments)
                except (orjson.JSONDecodeError, ValueError):
                    parsed_input = {}
                content.append({
                    "type":  "tool_use",
                    "id":    call.call_id,
                    "name":  call.name,
                    "input": parsed_input,
                })
            ct = estimate_tool_call_tokens(tc_result.calls)
            logger.info("messages tool_calls: model={} calls={}", model, len(tc_result.calls))
            resp = _build_message_response(msg_id, model, content, "tool_use", in_tokens, ct)
            # 注入结构化搜索信源（tool_use 场景）
            sources = adapter.search_sources_list()
            if sources:
                resp["search_sources"] = sources
            return resp

    logger.info(
        "messages request completed: model={} text_len={} think_len={} images={}",
        model, len(full_text), len(full_think), len(adapter.image_urls),
    )

    content = [{"type": "text", "text": full_text}]
    anns = adapter.annotations_list()
    if anns:
        content[0]["annotations"] = anns
    resp = _build_message_response(msg_id, model, content, "end_turn", in_tokens, out_tokens)
    sources = adapter.search_sources_list()
    if sources:
        resp["search_sources"] = sources
    return resp


__all__ = ["once_message"]
