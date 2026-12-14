"""Chat plumbing shared by the OpenAI, Anthropic and admin products.

Fire-and-forget quota/failure sync, retry policy, request-log routing and the
upstream app-chat SSE transport. Kept outside any single product so adapters
never import each other's private helpers.
"""

import asyncio

import orjson

from app.platform.logging.logger import logger
from app.platform.config.snapshot import get_config
from app.platform.errors import StreamIdleTimeout, UpstreamError, parse_retry_after
from app.control.account.runtime import get_refresh_service
from app.control.account.invalid_credentials import feedback_kind_for_error
from app.control.proxy.models import ProxyLease
from app.control.account.enums import FeedbackKind
from app.dataplane.account.selector import current_strategy
from app.dataplane.shared.enums import POOL_ID_TO_STR
from app.dataplane.proxy.adapters.headers import build_http_headers
from app.dataplane.proxy import get_proxy_runtime
from app.dataplane.proxy.adapters.session import (
    ResettableSession,
    build_session_kwargs,
)
from app.dataplane.reverse.protocol.xai_chat import build_chat_payload
from app.dataplane.reverse.protocol.xai_usage import (
    is_content_refusal_error,
    is_invalid_credentials_error,
)
from app.dataplane.reverse.runtime.endpoint_table import CHAT
from app.dataplane.reverse.transport.asset_upload import upload_from_input
from app.dataplane.reverse.transport.semantic_idle import (
    is_chat_stream_activity,
    with_semantic_idle_timeout,
)
from app.control.model.enums import ModeId

from typing import Any, AsyncGenerator

def _log_task_exception(task: "asyncio.Task") -> None:
    """Done-callback: log exceptions from fire-and-forget tasks."""
    exc = task.exception() if not task.cancelled() else None
    if exc:
        logger.warning("background task failed: task={} error={}", task.get_name(), exc)


def _upstream_body_excerpt(exc: UpstreamError, *, limit: int = 240) -> str:
    details = getattr(exc, "details", {})
    if not isinstance(details, dict):
        return "-"
    body = str(details.get("body", "") or "").replace("\n", "\\n")
    return body[:limit] or "-"


def _transport_upstream_error(exc: BaseException, *, context: str) -> UpstreamError:
    if isinstance(exc, UpstreamError):
        return exc
    body = str(exc).replace("\n", "\\n")[:400]
    return UpstreamError(
        f"{context}: {exc}",
        status=502,
        body=body,
    )


async def _quota_sync(token: str, mode_id: int) -> None:
    """Fire-and-forget: fetch real quota after a successful call."""
    try:
        if current_strategy() != "quota":
            return
        svc = get_refresh_service()
        if svc:
            await svc.refresh_call_async(token, mode_id)
    except Exception as exc:
        logger.warning(
            "chat quota sync failed: token={}... mode_id={} error={}",
            token[:10],
            mode_id,
            exc,
        )


async def _fail_sync(
    token: str, mode_id: int, exc: BaseException | None = None
) -> None:
    """Fire-and-forget: persist failure metadata after a failed call.

    In random mode this helper must not trigger upstream quota probes. It still
    records failures so 401 invalidation and local failure accounting continue
    to work unchanged.
    """
    try:
        svc = get_refresh_service()
        if svc:
            await svc.record_failure_async(token, mode_id, exc)
            if (
                current_strategy() == "quota"
                and getattr(exc, "status", None) == 429
            ):
                result = await svc.refresh_on_demand()
                logger.info(
                    "account on-demand refresh triggered: token={}... mode_id={} refreshed={} failed={} rate_limited={}",
                    token[:10],
                    mode_id,
                    result.refreshed,
                    result.failed,
                    result.rate_limited,
                )
    except Exception as e:
        logger.warning(
            "chat fail sync error: token={}... mode_id={} error={}",
            token[:10],
            mode_id,
            e,
        )


def _parse_retry_codes(s: str) -> frozenset[int]:
    """Parse retry status-code config from either a CSV string or a list."""
    result: set[int] = set()
    parts: list[object]
    if isinstance(s, str):
        parts = [part.strip() for part in s.split(",")]
    elif isinstance(s, (list, tuple, set)):
        parts = list(s)
    else:
        return frozenset()
    for part in parts:
        text = str(part).strip()
        if text.isdigit():
            result.add(int(text))
    return frozenset(result)


def _configured_retry_codes(cfg) -> frozenset[int]:
    """Read retry codes from current config, including legacy array keys."""
    raw = cfg.get("retry.on_codes")
    if raw is None:
        raw = cfg.get("retry.retry_status_codes", "429,401,503")
    return _parse_retry_codes(raw)


def _should_retry_upstream(exc: UpstreamError, retry_codes: frozenset[int]) -> bool:
    """Return whether this upstream error should switch to another token."""
    if is_content_refusal_error(exc):
        # A refusal is deterministic for the request: another account cannot help.
        return False
    return (
        exc.code == "upstream_response_empty"
        or exc.status in retry_codes
        or is_invalid_credentials_error(exc)
    )


def _feedback_kind(exc: BaseException) -> "FeedbackKind":
    """Map an upstream exception to the appropriate FeedbackKind."""
    return feedback_kind_for_error(exc)


def _mask_routed_key(token: str) -> str:
    return f"{token[:8]}...{token[-8:]}" if len(token) > 20 else token


def _set_request_log_routing(
    routing: dict[str, Any] | None,
    *,
    model: str,
    token: str | None = None,
    mode_id: int | None = None,
    pool_id: int | None = None,
) -> None:
    if routing is None:
        return
    if routing.get("virtual_model"):
        routing["resolved_model"] = model
    else:
        routing["model"] = model
    if token:
        routing["routed_key"] = _mask_routed_key(token)
        routing["routed_key_tail"] = token[-5:]
    if mode_id is not None:
        routing["mode_id"] = mode_id
    if pool_id is not None:
        routing["pool"] = POOL_ID_TO_STR.get(pool_id, "basic")


async def _prepare_file_attachments(token: str, file_inputs: list[str]) -> list[str]:
    """Upload OpenAI-style multimodal inputs and return Grok chat attachment IDs."""
    attachments: list[str] = []
    for file_input in file_inputs:
        if not file_input:
            continue
        file_id, _file_uri = await upload_from_input(token, file_input)
        if file_id:
            attachments.append(file_id)
    return attachments


async def _stream_chat(
    token: str,
    mode_id: "ModeId",
    message: str,
    files: list[str],
    *,
    tool_overrides: dict | None = None,
    model_config_override: dict | None = None,
    request_overrides: dict | None = None,
    proxy_lease: ProxyLease | None = None,
    timeout_s: float = 120.0,
) -> AsyncGenerator[str, None]:
    """Yield raw SSE lines from the Grok app-chat endpoint."""
    proxy = await get_proxy_runtime()
    lease = proxy_lease if proxy_lease is not None else await proxy.acquire()
    attachments = await _prepare_file_attachments(token, files)

    payload = build_chat_payload(
        message=message,
        mode_id=mode_id,
        file_attachments=attachments,
        tool_overrides=tool_overrides,
        model_config_override=model_config_override,
        request_overrides=request_overrides,
    )
    payload_bytes = orjson.dumps(payload)

    headers = build_http_headers(
        token,
        content_type="application/json",
        origin="https://grok.com",
        referer="https://grok.com/",
        lease=lease,
    )
    session_kwargs = build_session_kwargs(lease=lease)

    async with ResettableSession(**session_kwargs) as session:
        try:
            response = await session.post(
                CHAT,
                headers=headers,
                data=payload_bytes,
                timeout=timeout_s,
                stream=True,
            )
        except Exception as exc:
            raise _transport_upstream_error(
                exc, context="Chat transport failed"
            ) from exc

        if response.status_code != 200:
            try:
                body = response.content.decode("utf-8", "replace")[:400]
            except Exception:
                body = ""
            raise UpstreamError(
                f"Chat upstream returned {response.status_code}",
                status=response.status_code,
                body=body,
                retry_after_s=parse_retry_after(
                    getattr(response, "headers", {}).get("Retry-After")
                ),
            )

        stream_idle_timeout_s = get_config().get_float(
            "chat.stream_idle_timeout", timeout_s
        )
        try:
            async for line in with_semantic_idle_timeout(
                response.aiter_lines(),
                stream_idle_timeout_s,
                is_chat_stream_activity,
            ):
                yield line
        except StreamIdleTimeout:
            raise
        except Exception as exc:
            raise _transport_upstream_error(
                exc, context="Chat stream read failed"
            ) from exc



__all__ = [
    "_configured_retry_codes",
    "_fail_sync",
    "_feedback_kind",
    "_log_task_exception",
    "_set_request_log_routing",
    "_should_retry_upstream",
    "_stream_chat",
    "_quota_sync",
    "_upstream_body_excerpt",
]
