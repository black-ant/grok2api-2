"""Row ⇄ record conversion for the SQLite backend.

All functions here are pure (no connection handling, no locking) so they can
be reused by the query layer and unit-tested in isolation.
"""

import json
from typing import Any

from ..models import AccountRecord
from ._local_schema import TABLE

#: Quota modes exposed by the compact admin-list payload, with the column
#: that stores each window and whether it is always present.
TOKEN_PAYLOAD_QUOTAS = (
    ("auto",     "quota_auto",     True),
    ("fast",     "quota_fast",     True),
    ("expert",   "quota_expert",   True),
    ("heavy",    "quota_heavy",    False),
    ("grok_4_3", "quota_grok_4_3", False),  # 补上，避免 super/heavy 账号余额显示为空
    ("console",  "quota_console",  True),
)


def row_to_record(row: Any) -> AccountRecord:
    """Deserialise a ``SELECT *`` row into an :class:`AccountRecord`."""
    d = dict(row)
    d["tags"] = json.loads(d.get("tags") or "[]")
    heavy_raw = d.pop("quota_heavy", "{}") or "{}"
    grok_4_3_raw = d.pop("quota_grok_4_3", "{}") or "{}"
    console_raw = d.pop("quota_console", "{}") or "{}"
    heavy_dict = json.loads(heavy_raw)
    grok_4_3_dict = json.loads(grok_4_3_raw)
    console_dict = json.loads(console_raw)
    d["quota"] = {
        "auto": json.loads(d.pop("quota_auto", "{}") or "{}"),
        "fast": json.loads(d.pop("quota_fast", "{}") or "{}"),
        "expert": json.loads(d.pop("quota_expert", "{}") or "{}"),
        **({"heavy": heavy_dict} if heavy_dict else {}),
        **({"grok_4_3": grok_4_3_dict} if grok_4_3_dict else {}),
        **({"console": console_dict} if console_dict else {}),
    }
    d["ext"] = json.loads(d.get("ext") or "{}")
    return AccountRecord.model_validate(d)


def record_to_row(record: AccountRecord, revision: int) -> dict[str, Any]:
    """Serialise an :class:`AccountRecord` into column → value pairs."""
    qs = record.quota_set()
    return {
        "token": record.token,
        "pool": record.pool,
        "status": record.status.value,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
        "tags": json.dumps(record.tags),
        "quota_auto": json.dumps(qs.auto.to_dict()),
        "quota_fast": json.dumps(qs.fast.to_dict()),
        "quota_expert": json.dumps(qs.expert.to_dict()),
        "quota_heavy": json.dumps(qs.heavy.to_dict()) if qs.heavy else "{}",
        "quota_grok_4_3": json.dumps(qs.grok_4_3.to_dict()) if qs.grok_4_3 else "{}",
        "quota_console": json.dumps(qs.console.to_dict()) if qs.console else "{}",
        "usage_use_count": record.usage_use_count,
        "usage_fail_count": record.usage_fail_count,
        "usage_sync_count": record.usage_sync_count,
        "last_use_at": record.last_use_at,
        "last_fail_at": record.last_fail_at,
        "last_fail_reason": record.last_fail_reason,
        "last_sync_at": record.last_sync_at,
        "last_clear_at": record.last_clear_at,
        "state_reason": record.state_reason,
        "deleted_at": record.deleted_at,
        "ext": json.dumps(record.ext),
        "revision": revision,
    }


def parse_tags(raw: Any) -> list[str]:
    """Parse a stored tags column, tolerating corrupt JSON."""
    try:
        tags = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return tags if isinstance(tags, list) else []


def parse_email(raw: Any) -> str:
    """Extract ``ext.email`` from a stored ext column, tolerating corruption."""
    try:
        ext = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return ""
    if not isinstance(ext, dict):
        return ""
    return str(ext.get("email") or "").strip()


def payload_int(value: Any) -> int:
    """Coerce a nullable integer column to ``int``."""
    return int(value or 0)


def row_to_token_payload(row: Any) -> dict[str, Any]:
    """Build the compact admin-list payload from a flattened quota row."""
    quota: dict[str, dict[str, int]] = {}
    for mode, _column, always_include in TOKEN_PAYLOAD_QUOTAS:
        remaining = row[f"{mode}_remaining"]
        total = row[f"{mode}_total"]
        if always_include or remaining is not None or total is not None:
            quota[mode] = {
                "remaining": payload_int(remaining),
                "total": payload_int(total),
            }

    return {
        "token": row["token"],
        "email": parse_email(row["ext"]),
        "pool": row["pool"] or "basic",
        "status": row["status"],
        "created_at": row["created_at"],
        "quota": quota,
        "use_count": payload_int(row["usage_use_count"]),
        "fail_count": payload_int(row["usage_fail_count"]),
        "last_used_at": row["last_use_at"],
        "tags": parse_tags(row["tags"]),
    }


def token_payload_select_sql(table: str = TABLE) -> str:
    """Render the admin-list query with quota windows flattened in SQL."""
    quota_select = ", ".join(
        f"CASE WHEN json_valid({column}) "
        f"THEN json_extract({column}, '$.remaining') END AS {mode}_remaining, "
        f"CASE WHEN json_valid({column}) "
        f"THEN json_extract({column}, '$.total') END AS {mode}_total"
        for mode, column, _always_include in TOKEN_PAYLOAD_QUOTAS
    )
    return f"""
            SELECT
                token,
                pool,
                status,
                created_at,
                tags,
                ext,
                usage_use_count,
                usage_fail_count,
                last_use_at,
                {quota_select}
            FROM {table}
            WHERE deleted_at IS NULL
            ORDER BY updated_at DESC
            """
