"""Process-wide async engine cache and factories for the SQL backend.

Engines are cached by (dialect, normalised URL, connect args) so multiple
call sites (account + config backends) share one pool per target.
"""

import os
from threading import Lock
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from ._sql_url import prepare_url_and_connect_args

_ENGINE_CACHE_LOCK = Lock()
_ENGINE_CACHE: dict[tuple[str, str, str], AsyncEngine] = {}
_ENGINE_KEYS_BY_ID: dict[int, set[tuple[str, str, str]]] = {}


def _get_env_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def _is_serverless() -> bool:
    """Detect common serverless environments (Vercel, AWS Lambda, etc.)."""
    return bool(
        os.getenv("VERCEL")
        or os.getenv("AWS_LAMBDA_FUNCTION_NAME")
        or os.getenv("FUNCTIONS_WORKER_RUNTIME")  # Azure Functions
    )


def _sql_engine_kwargs(connect_args: dict[str, Any] | None) -> dict[str, Any]:
    # In serverless environments each function instance is short-lived and may
    # run concurrently.  Keep pools small to avoid exhausting DB connections.
    serverless = _is_serverless()
    kwargs: dict[str, Any] = {
        "pool_size":    _get_env_int("ACCOUNT_SQL_POOL_SIZE",    1 if serverless else 5,  minimum=1),
        "max_overflow": _get_env_int("ACCOUNT_SQL_MAX_OVERFLOW", 2 if serverless else 10, minimum=0),
        "pool_timeout": _get_env_int("ACCOUNT_SQL_POOL_TIMEOUT", 30, minimum=1),
        "pool_recycle": _get_env_int("ACCOUNT_SQL_POOL_RECYCLE", 1800, minimum=0),
        "pool_pre_ping": True,
        "pool_use_lifo": True,
    }
    if connect_args:
        kwargs["connect_args"] = connect_args
    return kwargs


def _get_or_create_engine(
    cache_key: tuple[str, str, str],
    normalized_url: str,
    connect_args: dict[str, Any] | None,
) -> AsyncEngine:
    with _ENGINE_CACHE_LOCK:
        engine = _ENGINE_CACHE.get(cache_key)
        if engine is not None:
            return engine

        engine = create_async_engine(normalized_url, **_sql_engine_kwargs(connect_args))
        _ENGINE_CACHE[cache_key] = engine
        _ENGINE_KEYS_BY_ID.setdefault(id(engine), set()).add(cache_key)
        return engine


def evict_cached_engine(engine: AsyncEngine) -> None:
    with _ENGINE_CACHE_LOCK:
        for key in _ENGINE_KEYS_BY_ID.pop(id(engine), set()):
            if _ENGINE_CACHE.get(key) is engine:
                _ENGINE_CACHE.pop(key, None)


def _engine_cache_key(dialect: str, normalized_url: str, connect_args: dict[str, Any] | None) -> tuple[str, str, str]:
    """Build a stable cache key from the normalized URL and connect args."""
    args_key = str(sorted(connect_args.items(), key=lambda kv: kv[0])) if connect_args else ""
    return (dialect, normalized_url, args_key)


def create_mysql_engine(url: str) -> AsyncEngine:
    """Create an async SQLAlchemy engine for MySQL."""
    normalized_url, connect_args = prepare_url_and_connect_args("mysql", (url or "").strip())
    return _get_or_create_engine(_engine_cache_key("mysql", normalized_url, connect_args), normalized_url, connect_args)


def create_pgsql_engine(url: str) -> AsyncEngine:
    """Create an async SQLAlchemy engine for PostgreSQL."""
    normalized_url, connect_args = prepare_url_and_connect_args("postgresql", (url or "").strip())
    return _get_or_create_engine(_engine_cache_key("postgresql", normalized_url, connect_args), normalized_url, connect_args)


__all__ = [
    "create_mysql_engine",
    "create_pgsql_engine",
    "evict_cached_engine",
]
