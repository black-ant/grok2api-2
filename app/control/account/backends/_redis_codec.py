"""HASH serialisation helpers for the Redis account backend.

Redis stores every record as a flat hash of strings; these pure helpers are
the only place that knows the mapping, so the repository module stays focused
on key layout and pipeline orchestration.
"""

import json
from typing import Any

from app.platform.runtime.clock import now_ms

from ..models import AccountRecord


def hash_field(h: dict[Any, Any], key: str) -> str:
    """Read *key* from a raw ``hgetall`` reply, tolerating bytes and misses."""
    value = h.get(key) or h.get(key.encode())
    return value.decode() if isinstance(value, bytes) else (value or "")


def record_to_hash(record: AccountRecord, revision: int) -> dict[str, str]:
    """Serialise a record into HASH field → string value pairs."""
    qs = record.quota_set()
    return {
        "pool":             record.pool,
        "status":           record.status.value,
        "created_at":       str(record.created_at),
        "updated_at":       str(record.updated_at),
        "tags":             json.dumps(record.tags),
        "quota_auto":       json.dumps(qs.auto.to_dict()),
        "quota_fast":       json.dumps(qs.fast.to_dict()),
        "quota_expert":     json.dumps(qs.expert.to_dict()),
        "quota_heavy":      json.dumps(qs.heavy.to_dict()) if qs.heavy else "{}",
        "quota_grok_4_3":   json.dumps(qs.grok_4_3.to_dict()) if qs.grok_4_3 else "{}",
        "quota_console":    json.dumps(qs.console.to_dict()) if qs.console else "{}",
        "usage_use_count":  str(record.usage_use_count),
        "usage_fail_count": str(record.usage_fail_count),
        "usage_sync_count": str(record.usage_sync_count),
        "last_use_at":      str(record.last_use_at or ""),
        "last_fail_at":     str(record.last_fail_at or ""),
        "last_fail_reason": record.last_fail_reason or "",
        "last_sync_at":     str(record.last_sync_at or ""),
        "last_clear_at":    str(record.last_clear_at or ""),
        "state_reason":     record.state_reason or "",
        "deleted_at":       str(record.deleted_at or ""),
        "ext":              json.dumps(record.ext),
        "revision":         str(revision),
    }


def hash_to_record(token: str, h: dict[Any, Any]) -> AccountRecord:
    """Rebuild an :class:`AccountRecord` from a raw ``hgetall`` reply."""
    def _s(k: str) -> str:
        return hash_field(h, k)

    def _i(k: str) -> int | None:
        v = _s(k)
        return int(v) if v else None

    return AccountRecord.model_validate({
        "token":            token,
        "pool":             _s("pool") or "basic",
        "status":           _s("status") or "active",
        "created_at":       _i("created_at") or now_ms(),
        "updated_at":       _i("updated_at") or now_ms(),
        "tags":             json.loads(_s("tags") or "[]"),
        "quota":            {
            "auto":   json.loads(_s("quota_auto")   or "{}"),
            "fast":   json.loads(_s("quota_fast")   or "{}"),
            "expert": json.loads(_s("quota_expert") or "{}"),
            **({
                "heavy": json.loads(_s("quota_heavy"))
            } if _s("quota_heavy") and _s("quota_heavy") != "{}" else {}),
            **({
                "grok_4_3": json.loads(_s("quota_grok_4_3"))
            } if _s("quota_grok_4_3") and _s("quota_grok_4_3") != "{}" else {}),
            **({
                "console": json.loads(_s("quota_console"))
            } if _s("quota_console") and _s("quota_console") != "{}" else {}),
        },
        "usage_use_count":  int(_s("usage_use_count")  or 0),
        "usage_fail_count": int(_s("usage_fail_count") or 0),
        "usage_sync_count": int(_s("usage_sync_count") or 0),
        "last_use_at":      _i("last_use_at"),
        "last_fail_at":     _i("last_fail_at"),
        "last_fail_reason": _s("last_fail_reason") or None,
        "last_sync_at":     _i("last_sync_at"),
        "last_clear_at":    _i("last_clear_at"),
        "state_reason":     _s("state_reason") or None,
        "deleted_at":       _i("deleted_at"),
        "ext":              json.loads(_s("ext") or "{}"),
        "revision":         int(_s("revision") or 0),
    })


__all__ = ["hash_field", "hash_to_record", "record_to_hash"]
