"""Console chat completion service — routes to console.x.ai/v1/responses.

通过 console.x.ai 端点访问 grok-4.3 / grok-4 等模型，
使用 grok.com SSO token 认证，免费账号可用。

与 chat.py 的区别：
- 不走 grok.com 的 app-chat SSE 端点
- 不消耗 grok.com 配额窗口
- 响应格式是标准 OpenAI Responses API SSE 事件流
- thinking 内容以 encrypted_content 形式返回（不可读，不透传）
"""

from typing import Any, AsyncGenerator


from app.platform.logging.logger import logger
from app.platform.config.snapshot import get_config
from app.platform.errors import RateLimitError
from app.control.proxy.models import ProxyLease
from app.products._account_selection import selection_max_retries
from app.products._model_fallback import (
    fallback_limit,
)
from app.products._routing import RoutingSession
from app.products._chat_shared import (
    _configured_retry_codes,
)
from .console_chat_once import once_console
from .console_chat_stream import stream_console
from ._format import (
    make_response_id,
)






def _reasoning_effort_from_emit_think(emit_think: bool | None) -> str:
    """将 emit_think 标志映射到 console API 的 reasoning effort。"""
    if emit_think is False:
        return "none"
    return "low"  # 默认 low，节省 token


async def completions(
    *,
    model: str,
    messages: list[dict],
    stream: bool = True,
    emit_think: bool | None = None,
    reasoning_effort: str | None = None,
    temperature: float = 0.7,
    top_p: float = 0.95,
    proxy_lease: ProxyLease | None = None,
    force_token: str | None = None,
    model_fallbacks: tuple[str, ...] = (),
    request_log_routing: dict[str, Any] | None = None,
    routing_session: RoutingSession | None = None,
) -> dict | AsyncGenerator[str, None]:
    """Entry point for console.x.ai chat completions.

    Returns an async generator for streaming, or a dict for non-streaming.
    """
    cfg = get_config()
    effort = reasoning_effort or _reasoning_effort_from_emit_think(emit_think)
    timeout_s = cfg.get_float("chat.timeout", 120.0)
    max_retries = 0 if force_token else selection_max_retries()
    retry_codes = _configured_retry_codes(cfg)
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
    max_attempts = max_retries + model_fallback_budget + 1
    response_id = make_response_id()

    logger.info(
        "console chat request: model={} stream={} messages={}",
        model, stream, len(messages),
    )

    from app.dataplane.account import _directory as _acct_dir
    if _acct_dir is None:
        raise RateLimitError("Account directory not initialised")
    directory = _acct_dir

    common = dict(
        cfg=cfg,
        model=model,
        messages=messages,
        effort=effort,
        temperature=temperature,
        top_p=top_p,
        force_token=force_token,
        max_retries=max_retries,
        max_attempts=max_attempts,
        model_fallback_budget=model_fallback_budget,
        retry_codes=retry_codes,
        response_id=response_id,
        timeout_s=timeout_s,
        directory=directory,
        request_log_routing=request_log_routing,
        route_session=route_session,
        proxy_lease=proxy_lease,
    )
    # ── Streaming path ────────────────────────────────────────────────────────
    if stream:
        return stream_console(**common)

    # ── Non-streaming path ────────────────────────────────────────────────────
    return await once_console(**common)




__all__ = ["completions"]
