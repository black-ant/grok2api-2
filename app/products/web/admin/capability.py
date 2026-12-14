"""Admin Grok account capability detection endpoints."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, Literal

import orjson
from fastapi import APIRouter, Depends
from fastapi.responses import Response
from pydantic import BaseModel, Field

from app.control.account.commands import ListAccountsQuery
from app.control.account.enums import FeedbackKind
from app.control.account.invalid_credentials import feedback_kind_for_error
from app.control.model import registry as model_registry
from app.control.model.enums import ModeId
from app.dataplane.account import get_account_directory
from app.dataplane.account.selector import current_strategy
from app.dataplane.shared.enums import POOL_ID_TO_STR
from app.dataplane.reverse.protocol.xai_chat import StreamAdapter, classify_line
from app.dataplane.reverse.protocol.xai_console_chat import (
    ConsoleStreamAdapter,
    build_console_payload,
    stream_console_chat,
)
from app.platform.config.snapshot import get_config
from app.platform.errors import ErrorKind, UpstreamError, ValidationError
from app.platform.logging.logger import logger
from app.platform.runtime.clock import now_s
from app.products._account_selection import reserve_account
from app.products._chat_shared import _stream_chat

from . import get_repo

if TYPE_CHECKING:
    from app.control.account.models import AccountRecord
    from app.control.account.repository import AccountRepository
    from app.control.model.spec import ModelSpec


from .capability_support import (
    _PAGE_SIZE,
    _token_id,
    _mask_token,
    _token_tail,
    _schedule_routing_outcome_sync,
    _account_payload,
    _model_payload,
    _probe_payload,
    _list_accounts,
    _preview_text,
    _error_payload,
    _scan_question,
)


router = APIRouter(prefix="/grok-capability", tags=["Admin - Grok Capability"])



class CapabilityScanRequest(BaseModel):
    model: str = Field(min_length=1)
    token_id: str | None = Field(default=None, min_length=16)
    selection_mode: Literal["key", "routing"] = "key"




















def _scan_models() -> list["ModelSpec"]:
    return [
        spec
        for spec in model_registry.list_enabled()
        if (spec.is_chat() or spec.is_console_chat()) and spec.supported_in_api
    ]






async def _find_account(
    repo: "AccountRepository",
    token_id: str,
) -> "AccountRecord | None":
    page_num = 1
    while True:
        page = await repo.list_accounts(
            ListAccountsQuery(page=page_num, page_size=_PAGE_SIZE)
        )
        for record in page.items:
            if getattr(record, "deleted_at", None):
                continue
            if _token_id(record.token) == token_id:
                return record
        if page_num * _PAGE_SIZE >= page.total:
            break
        page_num += 1
    return None










async def _probe_console_model(
    token: str,
    model_id: str,
    timeout_s: float,
    question: str,
) -> str:
    adapter = ConsoleStreamAdapter()
    parts: list[str] = []
    payload = build_console_payload(
        messages=[{"role": "user", "content": question}],
        model=model_id,
        temperature=0.0,
        top_p=1.0,
        reasoning_effort="none",
        stream=True,
    )
    async for event_type, data in stream_console_chat(token, payload, timeout_s=timeout_s):
        for token_text in adapter.feed(event_type, data):
            parts.append(token_text)
    return "".join(parts)


async def _probe_chat_model(
    token: str,
    spec: "ModelSpec",
    timeout_s: float,
    question: str,
    *,
    mode_id: int | None = None,
) -> str:
    adapter = StreamAdapter()
    parts: list[str] = []
    try:
        selected_mode_id = ModeId(int(spec.mode_id if mode_id is None else mode_id))
    except ValueError as exc:
        invalid_mode_id = spec.mode_id if mode_id is None else mode_id
        raise UpstreamError(f"Unsupported chat mode {int(invalid_mode_id)}", status=400) from exc

    async for line in _stream_chat(
        token=token,
        mode_id=selected_mode_id,
        message=question,
        files=[],
        timeout_s=timeout_s,
    ):
        event_type, data = classify_line(line)
        if event_type == "done":
            break
        if event_type != "data" or not data:
            continue
        for event in adapter.feed(data):
            if event.kind == "text":
                parts.append(event.content)
            elif event.kind == "soft_stop":
                return "".join(parts)
    return "".join(parts)


@router.get("/options")
async def capability_options(repo: "AccountRepository" = Depends(get_repo)):
    accounts = await _list_accounts(repo)
    models = _scan_models()
    return Response(
        content=orjson.dumps(
            {
                "object": "grok_capability_options",
                "accounts": [_account_payload(record) for record in accounts],
                "models": [_model_payload(spec) for spec in models],
                "selection_strategy": current_strategy(),
                "default_selection_mode": "routing",
            }
        ),
        media_type="application/json",
    )


@router.post("/scan")
async def scan_capabilities(
    req: CapabilityScanRequest,
    repo: "AccountRepository" = Depends(get_repo),
):
    model_by_id = {spec.model_name: spec for spec in _scan_models()}
    model_id = req.model.strip()
    spec = model_by_id.get(model_id)
    if spec is None:
        catalog_only = model_registry.get(model_id)
        if catalog_only is not None and not catalog_only.supported_in_api:
            raise ValidationError(
                f"Model {model_id!r} is catalog-only and cannot be scanned: "
                f"{catalog_only.availability_note or 'no local gateway is available'}",
                param="model",
                code="model_not_supported_in_api",
            )
        raise ValidationError(
            f"Unsupported scan model: {model_id}",
            param="model",
        )

    directory = None
    lease = None
    selected_token = ""
    selected_account_pool: str | None = None
    selected_mode_id = int(spec.mode_id)
    if req.selection_mode == "routing":
        directory = await get_account_directory(repo)
        lease, selected_mode_id = await reserve_account(directory, spec)
        selected_token = lease.token if lease is not None else ""
        selected_account_pool = (
            POOL_ID_TO_STR.get(lease.pool_id) if lease is not None else None
        )
        account = (
            next(iter(await repo.get_accounts([lease.token])), None)
            if lease is not None
            else None
        )
    else:
        if not req.token_id:
            raise ValidationError("token_id is required for key mode", param="token_id")
        account = await _find_account(repo, req.token_id)
        if account is None:
            raise ValidationError("Grok token not found", param="token_id")
        selected_token = account.token
        selected_account_pool = account.pool or "basic"

    timeout_s = get_config().get_float("chat.timeout", 120.0)
    question = _scan_question()
    started_at = int(time.time() * 1000)
    started = time.perf_counter()
    results: list[dict[str, Any]] = []

    item_started = time.perf_counter()
    base = {
        **_model_payload(spec),
        "selection_mode": req.selection_mode,
        "selection_strategy": current_strategy(),
        "selected_mode_id": selected_mode_id,
        "account_pool": selected_account_pool,
        "probe": _probe_payload(spec, model_id, selected_mode_id),
    }
    if selected_token:
        base.update(
            {
                "token_id": _token_id(selected_token),
                "token_tail": _token_tail(selected_token),
            }
        )

    fail_exc: BaseException | None = None
    success = False
    if not selected_token:
        results.append(
            {
                **base,
                "status": "unavailable",
                "http_status": 503,
                "error_type": ErrorKind.SERVER,
                "error_code": "account_unavailable",
                "message": "实际发送池无可用 Key",
                "body_preview": "",
                "duration_ms": round((time.perf_counter() - item_started) * 1000, 2),
                "question": question,
                "response_preview": "",
            }
        )
    else:
        try:
            if spec.is_console_chat():
                text = await _probe_console_model(selected_token, model_id, timeout_s, question)
            else:
                text = await _probe_chat_model(
                    selected_token,
                    spec,
                    timeout_s,
                    question,
                    mode_id=selected_mode_id,
                )
            if not text.strip():
                raise UpstreamError("模型未返回消息", status=502)
            success = True
            results.append(
                {
                    **base,
                    "status": "available",
                    "http_status": 200,
                    "duration_ms": round((time.perf_counter() - item_started) * 1000, 2),
                    "message": "OK",
                    "question": question,
                    "response_preview": _preview_text(text),
                }
            )
        except Exception as exc:
            fail_exc = exc
            error = _error_payload(exc)
            results.append(
                {
                    **base,
                    **error,
                    "duration_ms": round((time.perf_counter() - item_started) * 1000, 2),
                    "question": question,
                    "response_preview": "",
                }
            )
        finally:
            if lease is not None and directory is not None:
                await directory.release(lease)
                feedback_kind = (
                    FeedbackKind.SUCCESS
                    if success
                    else feedback_kind_for_error(fail_exc)
                )
                await directory.feedback(
                    lease.token,
                    feedback_kind,
                    selected_mode_id,
                    now_s_val=now_s(),
                )
                _schedule_routing_outcome_sync(
                    lease.token,
                    selected_mode_id,
                    success=success,
                    exc=fail_exc,
                )

    available = sum(1 for item in results if item.get("status") == "available")
    report = {
        "object": "grok_capability_report",
        "started_at": started_at,
        "duration_ms": round((time.perf_counter() - started) * 1000, 2),
        "token": _account_payload(account) if account is not None else None,
        "selection_mode": req.selection_mode,
        "selection_strategy": current_strategy(),
        "question": question,
        "summary": {
            "total": len(results),
            "available": available,
            "failed": len(results) - available,
        },
        "results": results,
    }
    logger.info(
        "admin grok capability scan completed: token={} model={} available={} duration_ms={}",
        _mask_token(selected_token) if selected_token else "-",
        model_id,
        available,
        report["duration_ms"],
    )
    return Response(content=orjson.dumps(report), media_type="application/json")


__all__ = ["router"]
