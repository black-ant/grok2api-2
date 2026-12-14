"""Parity tests for the shared console quota policy.

The policy is expressed twice on purpose — as a Python evaluator (used by
the Redis backend) and as rendered SQL (used by SQL backends, so filtering
stays server-side). These tests feed the same record matrix to both and
require identical answers, which is what previously had to be kept in sync
by hand across four implementations.
"""

import json
import sqlite3

import pytest

from app.control.account.backends import _console_rules as rules
from app.control.account.quota_defaults import (
    BASIC_CONSOLE_LIMIT,
    BASIC_CONSOLE_WINDOW_SECONDS,
)

NOW = 1_700_000_000_000
HOUR = 3_600_000


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _dump(value):
    return None if value is None else json.dumps(value)


def _make_db(rows: list[dict]) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE accounts ("
        " token TEXT PRIMARY KEY,"
        " status TEXT,"
        " deleted_at INTEGER,"
        " state_reason TEXT,"
        " usage_use_count INTEGER,"
        " quota_console TEXT,"
        " ext TEXT)"
    )
    for index, row in enumerate(rows):
        conn.execute(
            "INSERT INTO accounts VALUES (?,?,?,?,?,?,?)",
            (
                f"tok{index}",
                row.get("status", "active"),
                row.get("deleted_at"),
                row.get("state_reason"),
                row.get("usage_use_count", 0),
                _dump(row.get("quota_console")),
                _dump(row.get("ext")),
            ),
        )
    conn.commit()
    return conn


def _sql_tokens(conn: sqlite3.Connection, where: str, params: tuple) -> set[str]:
    sql = f"SELECT token FROM accounts WHERE {where}"
    return {row[0] for row in conn.execute(sql, params).fetchall()}


# ---------------------------------------------------------------------------
# Rule 1 — stale console windows
# ---------------------------------------------------------------------------

RESET_MATRIX = [
    # exhausted, never reset → normal budget recovery
    ({"remaining": 0, "reset_at": None}, True),
    ({"remaining": -3, "reset_at": NOW - 5}, True),
    # data-quality case M6: quota left but reset_at already past
    ({"remaining": 5, "reset_at": NOW - 1}, True),
    ({"reset_at": NOW - 1}, True),
    # healthy windows
    ({"remaining": 0, "reset_at": NOW + HOUR}, False),
    ({"remaining": 5, "reset_at": NOW + 1}, False),
    ({"remaining": 5, "reset_at": None}, False),
    # SQL NULL semantics: a missing "remaining" never triggers the exhausted
    # branch on its own (compare against NULL is not true).
    ({"remaining": None, "reset_at": None}, False),
    ({"reset_at": None}, False),
    ({}, False),
    (None, False),
    # text-encoded numbers, and SQL CAST() treating garbage as 0
    ({"remaining": "0", "reset_at": None}, True),
    ({"remaining": "abc", "reset_at": None}, True),
    ({"remaining": "12", "reset_at": NOW + 1}, False),
]


def test_reset_policy_python_matches_expected():
    for quota, expected in RESET_MATRIX:
        actual = rules.is_console_window_expired(quota, NOW)
        assert actual is expected, (quota, actual, expected)


def test_reset_policy_sqlite_matches_python():
    rows = [{"quota_console": quota} for quota, _ in RESET_MATRIX]
    conn = _make_db(rows)
    where = rules.console_reset_where("sqlite", now_param="?")
    sql_tokens = _sql_tokens(conn, where, (NOW, NOW))
    py_tokens = {
        f"tok{index}"
        for index, (quota, _) in enumerate(RESET_MATRIX)
        if rules.is_console_window_expired(quota, NOW)
    }
    assert sql_tokens == py_tokens


def test_reset_policy_ignores_inactive_and_deleted():
    rows = [
        {"quota_console": {"remaining": 0, "reset_at": None}},
        {"status": "cooling", "quota_console": {"remaining": 0, "reset_at": None}},
        {"status": "disabled", "quota_console": {"remaining": 0, "reset_at": None}},
        {"deleted_at": NOW - 1, "quota_console": {"remaining": 0, "reset_at": None}},
    ]
    conn = _make_db(rows)
    where = rules.console_reset_where("sqlite", now_param="?")
    assert _sql_tokens(conn, where, (NOW, NOW)) == {"tok0"}

    for row in rows[1:]:
        assert not rules.should_reset_console_account(
            status=row.get("status", "active"),
            deleted_at=row.get("deleted_at"),
            quota=row["quota_console"],
            now=NOW,
        )
    assert rules.should_reset_console_account(
        status="active",
        deleted_at=None,
        quota={"remaining": 0, "reset_at": None},
        now=NOW,
    )


def test_reset_payload_is_canonical():
    payload = rules.console_reset_payload(NOW)
    assert payload == {
        "remaining": BASIC_CONSOLE_LIMIT,
        "total": BASIC_CONSOLE_LIMIT,
        "window_seconds": BASIC_CONSOLE_WINDOW_SECONDS,
        "reset_at": None,
        "synced_at": NOW,
        "source": 0,
    }


# ---------------------------------------------------------------------------
# Rule 2 — console 429 lock-out recovery
# ---------------------------------------------------------------------------

RECOVERY_MATRIX = [
    ({"expired_at": NOW - 2 * HOUR}, 10, True),
    ({"expired_at": NOW - 2 * HOUR}, 6, True),
    ({"expired_at": NOW - 2 * HOUR}, 5, False),  # strict >
    ({"expired_at": NOW - 2 * HOUR}, 0, False),
    ({"expired_at": NOW - HOUR}, 10, True),  # boundary is inclusive
    ({"expired_at": NOW - HOUR + 1}, 10, False),
    ({"expired_at": None}, 10, False),
    ({}, 10, False),
    (None, 10, False),
    ({"expired_at": "123"}, 10, True),
]


def _recovery_row(ext, use_count, **overrides):
    row = {
        "status": "expired",
        "state_reason": rules.CONSOLE_RECOVERY_REASON,
        "usage_use_count": use_count,
        "ext": ext,
    }
    row.update(overrides)
    return row


def test_recovery_policy_python_matches_expected():
    for ext, use_count, expected in RECOVERY_MATRIX:
        row = _recovery_row(ext, use_count)
        actual = rules.should_recover_console_account(
            status=row["status"],
            deleted_at=row.get("deleted_at"),
            state_reason=row["state_reason"],
            use_count=row["usage_use_count"],
            ext=ext,
            now=NOW,
        )
        assert actual is expected, (ext, use_count, actual, expected)


def test_recovery_policy_sqlite_matches_python():
    rows = [_recovery_row(ext, use_count) for ext, use_count, _ in RECOVERY_MATRIX]
    conn = _make_db(rows)
    where = rules.console_recovery_where("sqlite", threshold_param="?")
    sql_tokens = _sql_tokens(conn, where, (rules.console_recovery_cutoff(NOW),))
    py_tokens = {
        f"tok{index}"
        for index, (ext, use_count, _) in enumerate(RECOVERY_MATRIX)
        if rules.should_recover_console_account(
            status="expired",
            deleted_at=None,
            state_reason=rules.CONSOLE_RECOVERY_REASON,
            use_count=use_count,
            ext=ext,
            now=NOW,
        )
    }
    assert sql_tokens == py_tokens


@pytest.mark.parametrize(
    "overrides",
    [
        {"status": "active"},
        {"status": "cooling"},
        {"deleted_at": NOW - 1},
        {"state_reason": "unauthorized"},
        {"state_reason": None},
    ],
)
def test_recovery_policy_rejects_non_lockout_rows(overrides):
    ext = {"expired_at": NOW - 2 * HOUR}
    row = _recovery_row(ext, 10, **overrides)
    conn = _make_db([row])
    where = rules.console_recovery_where("sqlite", threshold_param="?")
    assert _sql_tokens(conn, where, (rules.console_recovery_cutoff(NOW),)) == set()
    assert not rules.should_recover_console_account(
        status=row["status"],
        deleted_at=row.get("deleted_at"),
        state_reason=row["state_reason"],
        use_count=10,
        ext=ext,
        now=NOW,
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def test_strip_expired_marks_does_not_mutate_input():
    ext = {
        "expired_at": NOW,
        "expired_reason": "x",
        "console_429_count": 3,
        "console_429_last_at": NOW,
        "keep": 1,
    }
    cleaned = rules.strip_expired_marks(ext)
    assert cleaned == {"keep": 1}
    assert len(ext) == 5


def test_strip_expired_marks_tolerates_bad_payload():
    assert rules.strip_expired_marks(None) == {}
    assert rules.strip_expired_marks("not-a-dict") == {}


def test_cast_int_follows_sql_semantics():
    assert rules.cast_int(None) is None
    assert rules.cast_int(7) == 7
    assert rules.cast_int(-1.9) == -1
    assert rules.cast_int("42") == 42
    assert rules.cast_int("12abc") == 12
    assert rules.cast_int("-3") == -3
    assert rules.cast_int("abc") == 0


# ---------------------------------------------------------------------------
# Dialect rendering (string-level, no database required)
# ---------------------------------------------------------------------------


def test_mysql_rendering_uses_signed_cast():
    where = rules.console_reset_where("mysql", now_param=":now")
    assert "CAST(JSON_EXTRACT(quota_console, '$.remaining') AS SIGNED)" in where
    recovery = rules.console_recovery_where("mysql", threshold_param=":threshold")
    assert "CAST(JSON_EXTRACT(ext, '$.expired_at') AS SIGNED)" in recovery


def test_postgresql_rendering_uses_json_arrow():
    where = rules.console_reset_where("postgresql", now_param=":now")
    assert "(quota_console->>'remaining')::bigint" in where
    assert "(quota_console->>'reset_at') IS NULL" in where


def test_unknown_dialect_is_rejected():
    with pytest.raises(ValueError):
        rules.console_reset_where("oracle", now_param="?")
