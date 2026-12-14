"""Non-streaming path for the console.x.ai chat adapter."""

import asyncio
from typing import Any


from app.platform.logging.logger import logger
from app.platform.errors import RateLimitError, UpstreamError
from app.platform.runtime.clock import now_s
from app.platform.tokens import estimate_prompt_tokens, estimate_tokens
from app.control.account.enums import FeedbackKind
from app.control.account.invalid_credentials import feedback_kind_for_error
from app.control.proxy.models import ProxyLease
from app.control.model.cooldown import (
    ModelAdmission,
    admit_model,
    release_probe,
)
from app.control.model.registry import resolve as resolve_model
from app.dataplane.reverse.protocol.xai_console_chat import (
    build_console_payload,
    ConsoleStreamAdapter,
    raise_if_empty_console_response,
    raise_if_incomplete_console_response,
    stream_console_chat,
)
from app.products._account_selection import reserve_account
from app.products._model_fallback import (
    note_model_failure,
    note_model_success,
)
from app.products._routing import RoutingSession
from app.products._chat_shared import (
    _log_task_exception,
    _set_request_log_routing,
    _should_retry_upstream,
)
from ._format import (
    make_chat_response,
    build_usage,
)
from .console_quota import _fail_sync, _quota_sync


async def once_console(
    *,
    cfg: Any,
    model: str,
    messages: list[dict],
    effort: str | None,
    temperature: float,
    top_p: float,
    force_token: str | None,
    max_retries: int,
    max_attempts: int,
    model_fallback_budget: int,
    retry_codes: frozenset[int],
    response_id: str,
    timeout_s: float,
    directory: Any,
    request_log_routing: dict[str, Any] | None,
    route_session: RoutingSession,
    proxy_lease: ProxyLease | None,
) -> dict:
    """Run one non-streaming console request and build the chat response."""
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
        fail_exc: BaseException | None = None
        _retry = False
        adapter = ConsoleStreamAdapter()

        try:
            payload = build_console_payload(
                messages=messages,
                model=current_model,
                temperature=temperature,
                top_p=top_p,
                reasoning_effort=effort,
                stream=True,  # 始终用流式，非流式在本地聚合
            )

            try:
                stream_kwargs = {"timeout_s": timeout_s}
                if proxy_lease is not None:
                    stream_kwargs["proxy_lease"] = proxy_lease
                async for event_type, data in stream_console_chat(
                    token,
                    payload,
                    **stream_kwargs,
                ):
                    adapter.feed(event_type, data)

                raise_if_empty_console_response(adapter)
                raise_if_incomplete_console_response(adapter)
                usage_data = adapter.usage
                prompt_tokens = (
                    usage_data.get("input_tokens", 0) if usage_data else
                    estimate_prompt_tokens(messages)
                )
                completion_tokens = (
                    usage_data.get("output_tokens", 0) if usage_data else
                    estimate_tokens(adapter.full_text)
                )
                usage = build_usage(prompt_tokens, completion_tokens)
                result = make_chat_response(
                    current_model,
                    adapter.full_text,
                    response_id=response_id,
                    usage=usage,
                )
                success = True
                logger.info(
                    "console chat non-stream completed: model={} tokens={}",
                    current_model, (usage_data or {}).get("total_tokens", "?"),
                )
                return result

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
                            "console chat non-stream model fallback: from={} to={} status={} token={}...",
                            previous_model,
                            current_model,
                            exc.status,
                            token[:8],
                        )
                    elif _should_retry_upstream(exc, retry_codes) and account_retries < max_retries:
                        account_retries += 1
                        _retry = True
                        logger.warning(
                            "console chat non-stream retry: attempt={}/{} status={}",
                            attempt + 1,
                            max_attempts,
                            exc.status,
                        )
                    else:
                        raise
                else:
                    raise

        finally:
            await directory.release(acct)
            kind = (
                FeedbackKind.SUCCESS if success
                else feedback_kind_for_error(fail_exc) if fail_exc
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
        if not success and _retry:
            excluded.append(token)

    raise RateLimitError("No available accounts after retries")

__all__ = ["once_console"]
