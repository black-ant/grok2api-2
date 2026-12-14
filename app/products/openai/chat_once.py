"""Non-streaming chat completion path."""

import asyncio
from typing import Any


from app.platform.logging.logger import logger
from app.platform.errors import RateLimitError, UpstreamError
from app.platform.runtime.clock import now_s
from app.platform.tokens import (
    estimate_prompt_tokens,
    estimate_tokens,
    estimate_tool_call_tokens,
)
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
from app.dataplane.reverse.protocol.tool_parser import parse_tool_calls
from ._format import (
    make_chat_response,
    make_tool_call_response,
    build_usage,
)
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


async def once_completions(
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
) -> dict:
    """Run one non-streaming chat request and build the response body."""
    excluded: list[str] = []
    token = ""
    adapter = StreamAdapter()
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
        adapter = StreamAdapter()  # fresh adapter per attempt

        try:
            try:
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
                stream_completed = False
                async for line in _stream_chat(**stream_kwargs):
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
                enforce_stream_terminal(stream_completed, protocol="chat")
                success = True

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
                            "chat model fallback: from={} to={} status={} token={}...",
                            previous_model,
                            current_model,
                            exc.status,
                            token[:8],
                        )
                    elif _should_retry_upstream(exc, retry_codes) and account_retries < max_retries:
                        account_retries += 1
                        _retry = True
                        logger.warning(
                            "chat retry scheduled: attempt={}/{} status={} token={}...",
                            attempt + 1,
                            max_attempts,
                            exc.status,
                            token[:8],
                        )
                else:
                    logger.warning(
                        "chat upstream failed: attempt={}/{} model={} status={} body={}",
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
            await directory.feedback(token, kind, selected_mode_id, now_s_val=now_s())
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
                logger.warning("chat image resolve failed: error={}", img_text)
            elif isinstance(img_text, str):
                if full_text:
                    full_text += "\n\n"
                full_text += img_text

    references = adapter.references_suffix()
    if references:
        full_text += references

    thinking_text = ("".join(adapter.thinking_buf) or None) if emit_think else None

    # ── Tool call detection (non-streaming) ──────────────────────────────────
    if tool_names:
        parse_result = parse_tool_calls(full_text, tool_names)
        if parse_result.calls:
            logger.info(
                "chat request tool_calls: attempt={}/{} model={} call_count={}",
                attempt + 1,
                max_attempts,
                current_model,
                len(parse_result.calls),
            )
            pt = estimate_prompt_tokens(message)
            resp = make_tool_call_response(
                current_model,
                parse_result.calls,
                prompt_content=message,
                response_id=response_id,
                usage=build_usage(pt, estimate_tool_call_tokens(parse_result.calls)),
            )
            # 注入结构化搜索信源（tool_calls 场景）
            sources = adapter.search_sources_list()
            if sources:
                resp["search_sources"] = sources
            return resp

    logger.info(
        "chat request completed: attempt={}/{} model={} text_len={} reasoning_len={} image_count={}",
        attempt + 1,
        max_attempts,
        current_model,
        len(full_text),
        len(thinking_text or ""),
        len(adapter.image_urls),
    )

    pt = estimate_prompt_tokens(message)
    ct = estimate_tokens(full_text)
    rt = estimate_tokens(thinking_text) if thinking_text else 0
    chat_anns = _to_chat_annotations(adapter.annotations_list())
    return make_chat_response(
        current_model,
        full_text,
        prompt_content=message,
        response_id=response_id,
        reasoning_content=thinking_text,
        search_sources=adapter.search_sources_list(),
        annotations=chat_anns or None,
        usage=build_usage(pt, ct + rt, reasoning_tokens=rt),
    )


__all__ = ["once_completions"]
