"""Chat completion service — orchestrates account selection, reverse, streaming."""

from typing import Any, AsyncGenerator


from app.platform.logging.logger import logger
from app.platform.config.snapshot import get_config
from app.platform.errors import RateLimitError, UpstreamError
from app.control.proxy.models import ProxyLease
from app.control.model.registry import resolve as resolve_model
from app.dataplane.reverse.protocol.tool_prompt import (
    build_tool_system_prompt,
    extract_tool_names,
    inject_into_message,
)
from ._format import (
    make_response_id,
)
from .chat_message import _extract_message
from app.products._account_selection import selection_max_retries
from app.products._chat_shared import (
    _configured_retry_codes,
    _set_request_log_routing,
    _should_retry_upstream,
)
from app.products._model_fallback import (
    fallback_limit,
)
from app.products._routing import RoutingSession
from .chat_once import once_completions
from .chat_stream import stream_completions






async def completions(
    *,
    model: str,
    messages: list[dict],
    stream: bool | None = None,
    emit_think: bool | None = None,
    reasoning_effort: str | None = None,
    tools: list[dict] | None = None,
    tool_choice: Any = None,
    temperature: float = 0.8,
    top_p: float = 0.95,
    request_overrides: dict | None = None,
    proxy_lease: ProxyLease | None = None,
    force_token: str | None = None,
    model_fallbacks: tuple[str, ...] = (),
    request_log_routing: dict[str, Any] | None = None,
    routing_session: RoutingSession | None = None,
) -> dict | AsyncGenerator[str, None]:
    """Entry point for /v1/chat/completions.

    Returns an async generator for streaming, or a dict for non-streaming.
    Supports account retries on configured HTTP status codes and pool-aware model
    fallback for virtual models after upstream 429 responses.
    """
    cfg = get_config()
    spec = resolve_model(model)
    _set_request_log_routing(request_log_routing, model=model)
    is_stream = stream if stream is not None else cfg.get_bool("features.stream", True)
    if emit_think is None:
        emit_think = cfg.get_bool("features.thinking", True)
    model_fallback_budget = fallback_limit(
        cfg,
        tuple(model_fallbacks),
        force_token=force_token,
    )
    route_session = routing_session or RoutingSession.from_model(
        model,
        candidates=tuple(model_fallbacks),
        routing=request_log_routing,
        fallback_budget=model_fallback_budget,
    )
    route_session.set_fallback_budget(model_fallback_budget)

    logger.info(
        "chat request accepted: model={} stream={} message_count={}",
        model,
        is_stream,
        len(messages),
    )

    # ── Console API 路由 (console.x.ai/v1/responses) ─────────────────────────
    if spec.is_console_chat():
        from .console_chat import completions as console_completions
        console_args = {
            "model": model,
            "messages": messages,
            "stream": is_stream,
            "emit_think": emit_think,
            "temperature": temperature,
            "top_p": top_p,
            "force_token": force_token,
            "model_fallbacks": model_fallbacks,
            "request_log_routing": request_log_routing,
            "routing_session": route_session,
        }
        if proxy_lease is None:
            return await console_completions(
                **console_args,
                reasoning_effort=reasoning_effort,
            )
        return await console_completions(
            **console_args,
            reasoning_effort=reasoning_effort,
            proxy_lease=proxy_lease,
        )
    # ─────────────────────────────────────────────────────────────────────────

    message, files = _extract_message(messages)
    if not message.strip():
        raise UpstreamError("Empty message after extraction", status=400)

    from app.dataplane.account import _directory as _acct_dir

    if _acct_dir is None:
        raise RateLimitError("Account directory not initialised")
    directory = _acct_dir

    max_retries = 0 if force_token else selection_max_retries()
    retry_codes = _configured_retry_codes(cfg)
    max_attempts = max_retries + model_fallback_budget + 1
    response_id = make_response_id()
    timeout_s = cfg.get_float("chat.timeout", 120.0)

    # ── Tool call setup ───────────────────────────────────────────────────────
    tool_names: list[str] = []
    if tools:
        tool_names = extract_tool_names(tools)
        tool_prompt = build_tool_system_prompt(tools, tool_choice)
        message = inject_into_message(message, tool_prompt)
    tool_overrides: dict | None = None

    # ── Streaming path ────────────────────────────────────────────────────────
    if is_stream:
        return stream_completions(
            cfg=cfg,
            model=model,
            message=message,
            files=files,
            tool_names=tool_names,
            tool_overrides=tool_overrides,
            request_overrides=request_overrides,
            max_attempts=max_attempts,
            max_retries=max_retries,
            model_fallback_budget=model_fallback_budget,
            retry_codes=retry_codes,
            directory=directory,
            request_log_routing=request_log_routing,
            route_session=route_session,
            response_id=response_id,
            timeout_s=timeout_s,
            proxy_lease=proxy_lease,
            force_token=force_token,
            emit_think=emit_think,
        )

    # ── Non-streaming path ────────────────────────────────────────────────────
    return await once_completions(
        cfg=cfg,
        model=model,
        message=message,
        files=files,
        tool_names=tool_names,
        tool_overrides=tool_overrides,
        request_overrides=request_overrides,
        max_attempts=max_attempts,
        max_retries=max_retries,
        model_fallback_budget=model_fallback_budget,
        retry_codes=retry_codes,
        directory=directory,
        request_log_routing=request_log_routing,
        route_session=route_session,
        response_id=response_id,
        timeout_s=timeout_s,
        proxy_lease=proxy_lease,
        force_token=force_token,
        emit_think=emit_think,
    )


__all__ = [
    "completions",
    "_configured_retry_codes",
    "_should_retry_upstream",
]
