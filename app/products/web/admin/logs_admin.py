"""Admin request-log and usage-audit endpoints.."""

import re
from typing import Any, Literal
import orjson
from fastapi import APIRouter, Query
from fastapi.responses import Response
from app.platform.errors import AppError, ErrorKind, ValidationError
from app.platform.request_logging import request_log_store
from app.platform.usage_audit import TRACKED_OPERATIONS, period_range

from . import _TAG_ADMIN_SYSTEM


router = APIRouter()


def _request_log_side_summary(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {"content_type": "", "bytes": 0, "truncated": False}
    return {
        "content_type": payload.get("content_type") or "",
        "bytes": payload.get("bytes") or 0,
        "truncated": bool(payload.get("truncated")),
    }


def _summarize_request_log(entry: dict[str, Any]) -> dict[str, Any]:
    """List rows only need metadata; bodies and headers load on demand."""
    summary = {
        key: value
        for key, value in entry.items()
        if key not in {"request", "response", "audit", "query_params"}
    }
    summary["request"] = _request_log_side_summary(entry.get("request"))
    summary["response"] = _request_log_side_summary(entry.get("response"))
    return summary


@router.get("/request-logs", tags=[_TAG_ADMIN_SYSTEM])
async def get_request_logs(
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    status: Literal["all", "2xx", "3xx", "4xx", "5xx"] = Query("all"),
):
    total = await request_log_store.count(status_class=status)
    return Response(
        content=orjson.dumps(
            {
                "retention_days": request_log_store.retention_days,
                "max_entries": request_log_store.max_entries,
                "retained_dates": request_log_store.retained_dates(),
                "total": total,
                "limit": limit,
                "offset": offset,
                "status": status,
                "items": [
                    _summarize_request_log(item)
                    for item in await request_log_store.list(
                        limit=limit, offset=offset, status_class=status
                    )
                ],
            }
        ),
        media_type="application/json",
    )


@router.get("/request-logs/{request_id}", tags=[_TAG_ADMIN_SYSTEM])
async def get_request_log_detail(request_id: str):
    if not re.fullmatch(r"[0-9a-f]{12}", request_id):
        raise ValidationError(
            "Invalid request log id",
            param="request_id",
            code="invalid_request_log_id",
        )
    entry = await request_log_store.get(request_id)
    if entry is None:
        raise AppError(
            "Request log not found",
            kind=ErrorKind.VALIDATION,
            code="request_log_not_found",
            status=404,
        )
    return Response(content=orjson.dumps(entry), media_type="application/json")


def _validate_audit_filters(period: str, operation: str | None) -> tuple[float, float, str, str]:
    if operation and operation not in TRACKED_OPERATIONS:
        raise ValidationError(
            f"Unsupported audit operation: {operation}",
            param="operation",
            code="invalid_audit_operation",
        )
    try:
        return period_range(period)
    except ValueError as exc:
        raise ValidationError(str(exc), param="period", code="invalid_audit_period") from exc


@router.get("/request-audits", tags=[_TAG_ADMIN_SYSTEM])
async def get_request_audits(
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    period: str = Query("24h"),
    operation: str | None = Query(None),
    model: str | None = Query(None),
    status: int | None = Query(None, ge=100, le=599),
):
    start_ts, end_ts, start_at, end_at = _validate_audit_filters(period, operation)
    total, items = await request_log_store.audit_page(
        limit=limit,
        offset=offset,
        start_ts=start_ts,
        end_ts=end_ts,
        operation=operation,
        model=model,
        status=status,
    )
    return Response(
        content=orjson.dumps(
            {
                "period": period,
                "range": {"start": start_at, "end": end_at},
                "retention_days": request_log_store.retention_days,
                "max_entries": request_log_store.max_entries,
                "retained_dates": request_log_store.retained_dates(),
                "total": total,
                "limit": limit,
                "offset": offset,
                "items": items,
            }
        ),
        media_type="application/json",
    )


@router.get("/request-audits/summary", tags=[_TAG_ADMIN_SYSTEM])
async def get_request_audit_summary(
    period: str = Query("24h"),
    operation: str | None = Query(None),
    model: str | None = Query(None),
    status: int | None = Query(None, ge=100, le=599),
):
    _validate_audit_filters(period, operation)
    summary = await request_log_store.audit_summary(
        period=period,
        operation=operation,
        model=model,
        status=status,
    )
    summary["retention_days"] = request_log_store.retention_days
    summary["max_entries"] = request_log_store.max_entries
    summary["retained_dates"] = request_log_store.retained_dates()
    return Response(content=orjson.dumps(summary), media_type="application/json")
