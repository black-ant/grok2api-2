"""Payload/probe formatting helpers for the capability scan endpoint."""

from __future__ import annotations
import asyncio
from hashlib import sha256
from random import choice
from typing import TYPE_CHECKING, Any
from app.control.account.commands import ListAccountsQuery
from app.control.account.runtime import get_refresh_service
from app.control.model import registry as model_registry
from app.control.model.enums import ModeId
from app.dataplane.account.selector import current_strategy
from app.platform.errors import AppError, ErrorKind


if TYPE_CHECKING:
    from app.control.account.models import AccountRecord
    from app.control.account.repository import AccountRepository
    from app.control.model.spec import ModelSpec

from app.products._chat_shared import _log_task_exception


_PAGE_SIZE = 2000


_SCAN_QUESTIONS: tuple[str, ...] = (
    "请用一句话说明雨后为什么会出现彩虹。",
    "请用一句话回答：2 加 3 等于几？",
    "请用一句话说明水为什么会结冰。",
    "请用一句话解释什么是 API。",
    "请用一句话说出太阳从哪个方向升起。",
    "请用一句话说明猫为什么会打呼噜。",
    "请用一句话解释什么是开源软件。",
    "请用一句话回答：一年通常有多少个月？",
    "请用一句话说明为什么要备份数据。",
    "请用一句话解释什么是模型推理。",
)


def _token_id(token: str) -> str:
    return sha256(token.encode("utf-8")).hexdigest()


def _mask_token(token: str) -> str:
    if len(token) <= 20:
        return token
    return f"{token[:8]}...{token[-8:]}"


def _token_tail(token: str) -> str:
    value = str(token or "").strip()
    return value[-4:] if value else "-"


async def _sync_routing_outcome(
    token: str,
    mode_id: int,
    *,
    success: bool,
    exc: BaseException | None = None,
) -> None:
    service = get_refresh_service()
    if service is None:
        return
    if success:
        if current_strategy() != "quota" and mode_id != int(ModeId.CONSOLE):
            return
        await service.refresh_call_async(token, mode_id)
        return
    await service.record_failure_async(token, mode_id, exc)
    if (
        current_strategy() == "quota"
        and mode_id != int(ModeId.CONSOLE)
        and getattr(exc, "status", None) == 429
    ):
        await service.refresh_on_demand()


def _schedule_routing_outcome_sync(
    token: str,
    mode_id: int,
    *,
    success: bool,
    exc: BaseException | None = None,
) -> None:
    task = asyncio.create_task(
        _sync_routing_outcome(token, mode_id, success=success, exc=exc)
    )
    task.add_done_callback(_log_task_exception)


def _account_payload(record: "AccountRecord") -> dict[str, Any]:
    email = str((record.ext or {}).get("email") or "").strip()
    token_mask = _mask_token(record.token)
    label = (
        f"{email} · {token_mask} · {record.pool or 'basic'} · {record.status}"
        if email
        else f"{token_mask} · {record.pool or 'basic'} · {record.status}"
    )
    return {
        "id": _token_id(record.token),
        "label": label,
        "email": email,
        "token_mask": token_mask,
        "pool": record.pool or "basic",
        "status": str(record.status),
        "tags": record.tags or [],
    }


def _model_kind(spec: "ModelSpec") -> str:
    return "console" if spec.is_console_chat() else "chat"


def _model_payload(spec: "ModelSpec") -> dict[str, Any]:
    return {
        "id": spec.model_name,
        "name": spec.public_name,
        "kind": _model_kind(spec),
        "pool": spec.pool_name(),
        "mode_id": int(spec.mode_id),
        "access": model_registry.access_tier(spec),
        "access_note": model_registry.access_note(spec),
    }


def _probe_payload(spec: "ModelSpec", model_id: str, mode_id: int) -> dict[str, Any]:
    """Describe what the probe actually sends upstream.

    The grok.com web gateway has no model-name field, so web models are probed
    by ``modeId`` only; console models are probed by model name.
    """
    if spec.is_console_chat():
        return {
            "transport": "console",
            "sent_model": model_id,
            "sent_mode": None,
            "note": f"console.x.ai 按模型名 {model_id} 探测",
        }
    try:
        mode = ModeId(int(mode_id)).to_api_str()
    except ValueError:
        mode = str(mode_id)
    return {
        "transport": "web",
        "sent_model": None,
        "sent_mode": mode,
        "note": f"grok.com Web 网关不接收模型名，只发送 modeId={mode}",
    }


async def _list_accounts(repo: "AccountRepository") -> list["AccountRecord"]:
    items: list["AccountRecord"] = []
    page_num = 1
    while True:
        page = await repo.list_accounts(
            ListAccountsQuery(page=page_num, page_size=_PAGE_SIZE)
        )
        items.extend(page.items)
        if page_num * _PAGE_SIZE >= page.total:
            break
        page_num += 1
    return [record for record in items if not getattr(record, "deleted_at", None)]


def _preview_text(value: str, limit: int = 240) -> str:
    text = " ".join(value.split())
    if len(text) <= limit:
        return text
    return f"{text[:limit]}..."


def _classify_error(status: int) -> str:
    if status == 401:
        return "unauthorized"
    if status == 403:
        return "forbidden"
    if status == 404:
        return "unavailable"
    if status == 429:
        return "rate_limited"
    if 400 <= status < 500:
        return "unavailable"
    return "unknown"


def _error_payload(exc: BaseException) -> dict[str, Any]:
    if isinstance(exc, AppError):
        body = str(exc.details.get("body") or "")[:400]
        return {
            "status": _classify_error(exc.status),
            "http_status": exc.status,
            "error_type": str(exc.kind),
            "error_code": exc.code,
            "message": exc.message,
            "body_preview": body,
        }
    return {
        "status": "unknown",
        "http_status": 0,
        "error_type": ErrorKind.SERVER,
        "error_code": "internal_error",
        "message": str(exc),
        "body_preview": "",
    }


def _scan_question() -> str:
    return choice(_SCAN_QUESTIONS)
