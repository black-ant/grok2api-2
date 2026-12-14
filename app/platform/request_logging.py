"""Request logging facade — middleware, singleton store, lease records."""

from __future__ import annotations
from contextvars import ContextVar
import time
import uuid
from typing import Any
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from app.platform.logging.logger import logger
from app.platform.usage_audit import build_audit_record

from ._request_payload import _DEFAULT_BODY_LIMIT, _DEFAULT_RETENTION_DAYS, _body_payload, _env_int, _env_max_entries, _env_prefixes, _headers_dict, _local_log_date, _path_matches, _query_params, _utc_now_iso
from .request_store import RequestLogStore



request_log_store = RequestLogStore(
    retention_days=_DEFAULT_RETENTION_DAYS,
    max_entries=_env_max_entries(),
)
_request_log_scope: ContextVar[dict[str, Any] | None] = ContextVar(
    'request_log_scope',
    default=None,
)
def record_proxy_lease(lease: Any) -> None:
    scope = _request_log_scope.get()
    if scope is None:
        return
    state = scope.setdefault('state', {})
    routing = state.setdefault('request_log_routing', {})
    if not isinstance(routing, dict):
        routing = {}
        state['request_log_routing'] = routing
    to_log = getattr(lease, 'request_log_proxy', None)
    if callable(to_log):
        routing['proxy'] = to_log()
class RequestLogMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        *,
        body_limit: int | None = None,
        retention_days: int | None = None,
        path_prefixes: tuple[str, ...] | None = None,
    ) -> None:
        self.app = app
        self.body_limit = body_limit or _env_int("REQUEST_LOG_BODY_LIMIT", _DEFAULT_BODY_LIMIT)
        self.path_prefixes = path_prefixes or _env_prefixes()
        request_log_store.configure(
            retention_days=retention_days or _DEFAULT_RETENTION_DAYS,
            max_entries=_env_max_entries(),
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http" or not _path_matches(str(scope.get("path") or ""), self.path_prefixes):
            await self.app(scope, receive, send)
            return

        request_body = bytearray()
        request_bytes = 0
        request_truncated = False
        response_body = bytearray()
        response_bytes = 0
        response_truncated = False
        response_status = 500
        response_headers: dict[str, str] = {}
        error: str | None = None
        started_ts = time.time()
        started_at = _utc_now_iso()
        log_date = _local_log_date()
        started_monotonic = time.perf_counter()
        scope_token = _request_log_scope.set(scope)

        async def logging_receive() -> Message:
            nonlocal request_bytes, request_truncated
            message = await receive()
            if message.get("type") == "http.request":
                chunk = message.get("body", b"") or b""
                request_bytes += len(chunk)
                if chunk and len(request_body) < self.body_limit:
                    remaining = self.body_limit - len(request_body)
                    request_body.extend(chunk[:remaining])
                    if len(chunk) > remaining:
                        request_truncated = True
                elif chunk:
                    request_truncated = True
            return message

        async def logging_send(message: Message) -> None:
            nonlocal response_bytes, response_truncated, response_status, response_headers
            if message.get("type") == "http.response.start":
                response_status = int(message.get("status") or 500)
                response_headers = _headers_dict(list(message.get("headers") or []))
            elif message.get("type") == "http.response.body":
                chunk = message.get("body", b"") or b""
                response_bytes += len(chunk)
                if chunk and len(response_body) < self.body_limit:
                    remaining = self.body_limit - len(response_body)
                    response_body.extend(chunk[:remaining])
                    if len(chunk) > remaining:
                        response_truncated = True
                elif chunk:
                    response_truncated = True
            await send(message)

        try:
            await self.app(scope, logging_receive, logging_send)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            state = scope.setdefault("state", {})
            if getattr(exc, "code", None):
                state["request_log_error"] = str(exc.code)
            raise
        finally:
            duration_ms = round((time.perf_counter() - started_monotonic) * 1000, 2)
            raw_headers = list(scope.get("headers") or [])
            request_headers = _headers_dict(raw_headers)
            path = str(scope.get("path") or "")
            query_string = scope.get("query_string") or b""
            client = scope.get("client") or (None, None)
            request_content_type = request_headers.get("content-type", "")
            response_content_type = response_headers.get("content-type", "")
            state = scope.get("state") or {}
            request_payload = _body_payload(
                bytes(request_body),
                content_type=request_content_type,
                total_bytes=request_bytes,
                truncated=request_truncated,
            )
            response_payload = _body_payload(
                bytes(response_body),
                content_type=response_content_type,
                total_bytes=response_bytes,
                truncated=response_truncated,
            )
            request_id = uuid.uuid4().hex[:12]
            routing = state.get("request_log_routing") or {}
            if isinstance(routing, dict):
                routing["downstream_status"] = response_status
                routing["downstream_outcome"] = (
                    "success" if 200 <= response_status < 300 else "error"
                )
                attempts = routing.get("route_attempts")
                if isinstance(attempts, list) and attempts:
                    last_attempt = attempts[-1]
                    if isinstance(last_attempt, dict):
                        last_attempt["downstream_status"] = response_status
            audit = build_audit_record(
                request_id=request_id,
                created_ts=started_ts,
                started_at=started_at,
                path=path,
                status_code=response_status,
                duration_ms=duration_ms,
                response_content_type=response_content_type,
                response_body=response_payload.get("body"),
                response_truncated=bool(response_payload.get("truncated")),
                routing=routing,
                state=state,
            )
            entry = {
                "id": request_id,
                "created_ts": started_ts,
                "started_at": started_at,
                "log_date": log_date,
                "method": str(scope.get("method") or ""),
                "path": path,
                "query": query_string.decode("utf-8", "replace"),
                "query_params": _query_params(query_string),
                "client": client[0],
                "status_code": response_status,
                "duration_ms": duration_ms,
                "routing": routing,
                "audit": audit,
                "error": error,
                "handler_error": state.get("request_log_error"),
                "request": {
                    "headers": request_headers,
                    **request_payload,
                },
                "response": {
                    "headers": response_headers,
                    **response_payload,
                },
            }
            _request_log_scope.reset(scope_token)
            try:
                await request_log_store.add(entry)
            except Exception as log_exc:
                logger.warning("request log write failed: error={}", log_exc)


__all__ = ["RequestLogMiddleware", "request_log_store"]

