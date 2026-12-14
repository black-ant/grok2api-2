"""Shared console quota-window policy.

Two business rules used to be re-implemented once per storage backend
(SQLite, MySQL, PostgreSQL, Redis) with no shared test:

1. Which console quota windows are stale and must be reset to defaults.
2. Which ``console_429_threshold_exceeded`` expired accounts are safe to
   auto-recover.

This module is the single source of truth. It offers:

* :func:`is_console_window_expired` / :func:`should_recover_console_account`
  — row-shaped evaluators for non-SQL backends.
* :func:`console_reset_where` / :func:`console_recovery_where` — renderers
  producing the equivalent SQL predicate per dialect, so SQL backends keep
  filtering server-side instead of scanning every row.
* Canonical reset payload and expired-mark cleanup helpers.

``tests/test_console_quota_rules.py`` runs the evaluators and the rendered
SQLite predicates over the same record matrix and asserts they agree, so
the four copies can no longer drift apart silently.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..enums import AccountStatus, QuotaSource
from ..quota_defaults import BASIC_CONSOLE_LIMIT, BASIC_CONSOLE_WINDOW_SECONDS

#: ``state_reason`` value marking a console 429 lock-out.
CONSOLE_RECOVERY_REASON = "console_429_threshold_exceeded"

#: Recovery requires *more than* this many successful uses (strict ``>``).
CONSOLE_RECOVERY_USE_COUNT = 5

#: Recovery only unlocks accounts locked out for at least this long.
CONSOLE_RECOVERY_MAX_AGE_MS = 3_600_000

#: Extension keys cleared when an expired account is recovered.
EXPIRED_MARK_KEYS = (
    "expired_at",
    "expired_reason",
    "console_429_count",
    "console_429_last_at",
)

#: SQL dialects understood by the renderers.
SQL_DIALECTS = ("sqlite", "mysql", "postgresql")


# ---------------------------------------------------------------------------
# Scalar coercion (must mirror SQL CAST semantics — see module docstring)
# ---------------------------------------------------------------------------


def cast_int(value: Any) -> int | None:
    """Coerce *value* like ``CAST(<json field> AS INTEGER)``.

    ``None`` stays ``None`` (SQL compares against NULL and the row does not
    match). Text follows SQLite/MySQL rules: leading digits are parsed and
    anything unparsable becomes ``0``. This keeps the Python evaluator in
    exact agreement with the rendered SQL predicates.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return 0
        try:
            return int(text)
        except ValueError:
            pass
        digits = ""
        for ch in text.lstrip("+-"):
            if not ch.isdigit():
                break
            digits += ch
        if not digits:
            return 0
        parsed = int(digits)
        return -parsed if text.startswith("-") else parsed
    return 0


# ---------------------------------------------------------------------------
# Rule 1 — stale console windows
# ---------------------------------------------------------------------------


def is_console_window_expired(quota: Any, now: int) -> bool:
    """Return whether the console window in *quota* needs a default reset.

    A window is reset when either:

    * it is exhausted (``remaining <= 0``) and its ``reset_at`` is absent or
      already in the past, or
    * ``reset_at`` is in the past even though quota remains (corrupt data
      written by manual patches / migrations / the historical M1 bug).
    """
    if not isinstance(quota, Mapping):
        return False
    remaining = cast_int(quota.get("remaining"))
    reset_at = cast_int(quota.get("reset_at"))
    if reset_at is not None and reset_at < now:
        return True
    return remaining is not None and remaining <= 0 and reset_at is None


def should_reset_console_account(
    *,
    status: str,
    deleted_at: Any,
    quota: Any,
    now: int,
) -> bool:
    """Return whether the account's console window must be reset now."""
    if status != AccountStatus.ACTIVE.value or deleted_at:
        return False
    return is_console_window_expired(quota, now)


def console_reset_payload(now: int) -> dict[str, Any]:
    """Return the canonical ``quota_console`` payload used after a reset."""
    return {
        "remaining": BASIC_CONSOLE_LIMIT,
        "total": BASIC_CONSOLE_LIMIT,
        "window_seconds": BASIC_CONSOLE_WINDOW_SECONDS,
        "reset_at": None,
        "synced_at": now,
        "source": int(QuotaSource.DEFAULT),
    }


# ---------------------------------------------------------------------------
# Rule 2 — console 429 lock-out recovery
# ---------------------------------------------------------------------------


def console_recovery_cutoff(now: int) -> int:
    """Return the latest ``ext.expired_at`` value eligible for recovery."""
    return now - CONSOLE_RECOVERY_MAX_AGE_MS


def should_recover_console_account(
    *,
    status: str,
    deleted_at: Any,
    state_reason: Any,
    use_count: Any,
    ext: Any,
    now: int,
) -> bool:
    """Return whether a ``console_429_threshold_exceeded`` lock-out expires now.

    Conditions (all must hold):

    * status is ``expired`` and the record is not soft-deleted,
    * ``state_reason`` is :data:`CONSOLE_RECOVERY_REASON`,
    * the account has more than :data:`CONSOLE_RECOVERY_USE_COUNT` uses,
    * ``ext.expired_at`` is present and at least an hour old.
    """
    if status != AccountStatus.EXPIRED.value or deleted_at:
        return False
    if state_reason != CONSOLE_RECOVERY_REASON:
        return False
    uses = cast_int(use_count) or 0
    if uses <= CONSOLE_RECOVERY_USE_COUNT:
        return False
    if not isinstance(ext, Mapping):
        return False
    expired_at = cast_int(ext.get("expired_at"))
    if expired_at is None:
        return False
    return expired_at <= console_recovery_cutoff(now)


def strip_expired_marks(ext: Any) -> dict[str, Any]:
    """Return *ext* without the lock-out bookkeeping keys."""
    clean = dict(ext) if isinstance(ext, Mapping) else {}
    for key in EXPIRED_MARK_KEYS:
        clean.pop(key, None)
    return clean


# ---------------------------------------------------------------------------
# SQL rendering — keeps filtering server-side for SQL backends
# ---------------------------------------------------------------------------


def _json_int(dialect: str, column: str, key: str) -> str:
    """Render a JSON field as an integer, NULL when the key is absent."""
    if dialect == "sqlite":
        return f"CAST(json_extract({column}, '$.{key}') AS INTEGER)"
    if dialect == "mysql":
        return f"CAST(JSON_EXTRACT({column}, '$.{key}') AS SIGNED)"
    if dialect == "postgresql":
        return f"({column}->>'{key}')::bigint"
    raise ValueError(f"unsupported SQL dialect: {dialect!r}")


def _json_key(dialect: str, column: str, key: str) -> str:
    """Render a raw JSON field access, NULL when the key is absent."""
    if dialect == "sqlite":
        return f"json_extract({column}, '$.{key}')"
    if dialect == "mysql":
        return f"JSON_EXTRACT({column}, '$.{key}')"
    if dialect == "postgresql":
        return f"({column}->>'{key}')"
    raise ValueError(f"unsupported SQL dialect: {dialect!r}")


def console_reset_where(dialect: str, *, now_param: str, column: str = "quota_console") -> str:
    """Render the ``WHERE`` fragment selecting stale console windows.

    *now_param* is the caller's placeholder (``?`` or ``:now``); it is
    rendered twice, so callers must bind the current timestamp twice.
    """
    remaining = _json_int(dialect, column, "remaining")
    reset_at = _json_int(dialect, column, "reset_at")
    reset_at_raw = _json_key(dialect, column, "reset_at")
    window = (
        "(("
        f"{remaining} <= 0"
        f" AND ({reset_at_raw} IS NULL OR {reset_at} < {now_param})"
        ") OR ("
        f"{reset_at_raw} IS NOT NULL AND {reset_at} < {now_param}"
        "))"
    )
    return (
        f"status = '{AccountStatus.ACTIVE.value}'"
        " AND deleted_at IS NULL"
        f" AND {window}"
    )


def console_recovery_where(
    dialect: str,
    *,
    threshold_param: str,
    column: str = "ext",
) -> str:
    """Render the ``WHERE`` fragment selecting recoverable lock-outs."""
    expired_at = _json_int(dialect, column, "expired_at")
    return (
        f"status = '{AccountStatus.EXPIRED.value}'"
        " AND deleted_at IS NULL"
        f" AND state_reason = '{CONSOLE_RECOVERY_REASON}'"
        f" AND usage_use_count > {CONSOLE_RECOVERY_USE_COUNT}"
        f" AND {expired_at} <= {threshold_param}"
    )


__all__ = [
    "CONSOLE_RECOVERY_MAX_AGE_MS",
    "CONSOLE_RECOVERY_REASON",
    "CONSOLE_RECOVERY_USE_COUNT",
    "EXPIRED_MARK_KEYS",
    "SQL_DIALECTS",
    "cast_int",
    "console_recovery_cutoff",
    "console_recovery_where",
    "console_reset_payload",
    "console_reset_where",
    "is_console_window_expired",
    "should_recover_console_account",
    "should_reset_console_account",
    "strip_expired_marks",
]
