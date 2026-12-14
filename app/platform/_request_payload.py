"""Pure helpers and defaults for request logging (no shared state)."""

from __future__ import annotations
import os
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import parse_qsl
import orjson



_DEFAULT_RETENTION_DAYS = 2
_DEFAULT_MAX_ENTRIES = 500
_DEFAULT_BODY_LIMIT = 64 * 1024
_DEFAULT_PATH_PREFIXES = ("/v1", "/webui/api", "/admin/api/debug/chat")
_LOG_FILE_PREFIX = "request_"
_LOG_FILE_SUFFIX = ".jsonl"
_REQUEST_STATUS_CLASSES = frozenset({"all", "2xx", "3xx", "4xx", "5xx"})
_USAGE_METRIC_KEYS = frozenset(
    {
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "input_tokens",
        "output_tokens",
        "cached_input_tokens",
        "cache_read_input_tokens",
        "cached_tokens",
        "reasoning_tokens",
        "prompt_tokens_details",
        "completion_tokens_details",
        "output_tokens_details",
    }
)
_SENSITIVE_KEY_PARTS = (
    "authorization",
    "api_key",
    "apikey",
    "app_key",
    "cookie",
    "password",
    "secret",
    "token",
)
def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    return value if value > 0 else default
def _env_max_entries() -> int:
    return _env_int("REQUEST_LOG_MAX_ENTRIES", _DEFAULT_MAX_ENTRIES)
def _env_prefixes() -> tuple[str, ...]:
    raw = os.getenv("REQUEST_LOG_PATH_PREFIXES")
    if not raw:
        return _DEFAULT_PATH_PREFIXES
    prefixes = tuple(part.strip() for part in raw.split(",") if part.strip())
    return prefixes or _DEFAULT_PATH_PREFIXES
def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower().replace("-", "_")
    if lowered in _USAGE_METRIC_KEYS:
        return False
    return any(part in lowered for part in _SENSITIVE_KEY_PARTS)
def _redact_json(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            str(key): "***REDACTED***" if _is_sensitive_key(str(key)) else _redact_json(child)
            for key, child in value.items()
        }
    if isinstance(value, list):
        return [_redact_json(item) for item in value]
    return value
def _decode_header(value: bytes) -> str:
    return value.decode("latin-1", "replace")
def _headers_dict(raw_headers: list[tuple[bytes, bytes]]) -> dict[str, str]:
    headers: dict[str, str] = {}
    for raw_key, raw_value in raw_headers:
        key = _decode_header(raw_key).lower()
        value = _decode_header(raw_value)
        headers[key] = "***REDACTED***" if _is_sensitive_key(key) else value
    return headers
def _query_params(query_string: bytes) -> dict[str, Any]:
    params: dict[str, Any] = {}
    for key, value in parse_qsl(query_string.decode("utf-8", "replace"), keep_blank_values=True):
        safe_value = "***REDACTED***" if _is_sensitive_key(key) else value
        if key in params:
            current = params[key]
            if isinstance(current, list):
                current.append(safe_value)
            else:
                params[key] = [current, safe_value]
        else:
            params[key] = safe_value
    return params
def _is_json_content_type(content_type: str) -> bool:
    lowered = content_type.lower()
    return "application/json" in lowered or "+json" in lowered
def _is_text_content_type(content_type: str) -> bool:
    lowered = content_type.lower()
    return (
        lowered.startswith("text/")
        or "application/x-www-form-urlencoded" in lowered
        or "application/xml" in lowered
        or "application/javascript" in lowered
        or "application/problem+json" in lowered
    )
def _body_payload(
    body: bytes,
    *,
    content_type: str,
    total_bytes: int,
    truncated: bool,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "content_type": content_type or "",
        "bytes": total_bytes,
        "truncated": truncated,
        "body": None,
    }
    if not body:
        return payload

    if _is_json_content_type(content_type):
        try:
            payload["body"] = _redact_json(orjson.loads(body))
            return payload
        except orjson.JSONDecodeError:
            pass

    text = body.decode("utf-8", "replace")
    if "application/x-www-form-urlencoded" in content_type.lower():
        form: dict[str, Any] = {}
        for key, value in parse_qsl(text, keep_blank_values=True):
            form[key] = "***REDACTED***" if _is_sensitive_key(key) else value
        payload["body"] = form
        return payload

    if _is_text_content_type(content_type) or "multipart/form-data" in content_type.lower():
        payload["body"] = text
        return payload

    payload["body"] = {
        "preview": text,
        "note": "binary or unknown content type; preview is truncated and lossy",
    }
    return payload
def _path_matches(path: str, prefixes: tuple[str, ...]) -> bool:
    for prefix in prefixes:
        normalized = prefix.rstrip("/") or "/"
        if path == normalized or path.startswith(normalized + "/"):
            return True
    return False
def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
def _local_log_date() -> str:
    return date.today().isoformat()
