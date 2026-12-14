"""Redis backend maintenance tests (previously uncovered).

Uses a tiny in-memory Redis stand-in so the console quota maintenance paths —
shared with the SQL backends via ``_console_rules`` — are exercised without a
server.
"""

import asyncio
import fnmatch
import json

import pytest

from app.control.account.backends._redis_codec import hash_to_record, record_to_hash
from app.control.account.backends.redis import RedisAccountRepository
from app.control.account.models import AccountRecord
from app.control.account.quota_defaults import (
    BASIC_CONSOLE_LIMIT,
    BASIC_CONSOLE_WINDOW_SECONDS,
)

NOW = 1_700_000_000_000
HOUR = 3_600_000


class FakePipeline:
    def __init__(self, store):
        self._store = store
        self._queued = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def hgetall(self, key):
        self._queued.append(key)

    async def execute(self):
        out = [await self._store.hgetall(k) for k in self._queued]
        self._queued.clear()
        return out


class FakeRedis:
    def __init__(self):
        self.kv = {}
        self.hashes = {}
        self.zsets = {}
        self.sets = {}

    async def incr(self, key):
        self.kv[key] = str(int(self.kv.get(key, "0")) + 1)
        return int(self.kv[key])

    async def get(self, key):
        return self.kv.get(key)

    async def setnx(self, key, value):
        if key in self.kv:
            return 0
        self.kv[key] = value
        return 1

    async def scan_iter(self, match="*"):
        for key in list(self.hashes):
            if fnmatch.fnmatch(key, match):
                yield key

    async def hgetall(self, key):
        return dict(self.hashes.get(key, {}))

    async def hget(self, key, field):
        return self.hashes.get(key, {}).get(field)

    async def hset(self, key, mapping=None):
        self.hashes.setdefault(key, {}).update({k: str(v) for k, v in (mapping or {}).items()})
        return len(mapping or {})

    async def zadd(self, key, mapping):
        self.zsets.setdefault(key, {}).update({k: float(v) for k, v in mapping.items()})

    async def zrangebyscore(self, key, min, max, withscores=False, start=0, num=None):
        lo = float(min) if min != "-inf" else float("-inf")
        hi = float(max) if max != "+inf" else float("inf")
        items = sorted(
            ((m, s) for m, s in self.zsets.get(key, {}).items() if lo <= s <= hi),
            key=lambda kv: (kv[1], kv[0]),
        )
        items = items[start:start + num if num is not None else None]
        return items if withscores else [m for m, _ in items]

    async def sadd(self, key, value):
        self.sets.setdefault(key, set()).add(value)

    async def srem(self, key, value):
        self.sets.setdefault(key, set()).discard(value)

    async def smembers(self, key):
        return set(self.sets.get(key, set()))

    def pipeline(self):
        return FakePipeline(self)

    async def aclose(self):
        return None


def _seed(store, token, **fields):
    store.hashes[f"accounts:record:{token}"] = {
        k: (v if isinstance(v, str) else json.dumps(v)) for k, v in fields.items()
    }


@pytest.fixture
def store():
    return FakeRedis()


def test_reset_only_touches_stale_active_windows(store, monkeypatch):
    monkeypatch.setattr(
        "app.control.account.backends.redis.now_ms", lambda: NOW
    )
    _seed(store, "stale", status="active",
          quota_console={"remaining": 0, "total": 20, "reset_at": None})
    _seed(store, "fresh", status="active",
          quota_console={"remaining": 5, "total": 20, "reset_at": NOW + HOUR})
    _seed(store, "cooling", status="cooling",
          quota_console={"remaining": 0, "total": 20, "reset_at": None})
    _seed(store, "gone", status="active", deleted_at=NOW - 1,
          quota_console={"remaining": 0, "total": 20, "reset_at": None})

    repo = RedisAccountRepository(store)
    assert asyncio.run(repo.reset_expired_console_windows()) == 1

    payload = json.loads(store.hashes["accounts:record:stale"]["quota_console"])
    assert payload["remaining"] == BASIC_CONSOLE_LIMIT
    assert payload["total"] == BASIC_CONSOLE_LIMIT
    assert payload["window_seconds"] == BASIC_CONSOLE_WINDOW_SECONDS
    assert payload["source"] == 0
    assert store.hashes["accounts:record:stale"]["revision"] == "1"
    assert store.zsets["accounts:revision_log"] == {"stale": 1.0}

    for untouched in ("fresh", "cooling", "gone"):
        value = json.loads(store.hashes[f"accounts:record:{untouched}"]["quota_console"])
        assert value["remaining"] != BASIC_CONSOLE_LIMIT or untouched == "fresh"


def test_reset_respects_corrupt_quota_payload(store, monkeypatch):
    monkeypatch.setattr(
        "app.control.account.backends.redis.now_ms", lambda: NOW
    )
    _seed(store, "broken", status="active", quota_console="not-json")
    _seed(store, "empty", status="active", quota_console={})

    repo = RedisAccountRepository(store)
    assert asyncio.run(repo.reset_expired_console_windows()) == 0
    assert store.hashes["accounts:record:broken"]["quota_console"] == "not-json"


def test_recover_unlocks_old_lockouts_only(store, monkeypatch):
    monkeypatch.setattr(
        "app.control.account.backends.redis.now_ms", lambda: NOW
    )
    _seed(store, "old", status="expired", state_reason="console_429_threshold_exceeded",
          usage_use_count="10",
          ext={"expired_at": NOW - 2 * HOUR, "expired_reason": "threshold",
               "console_429_count": 3, "console_429_last_at": NOW, "keep": "me"})
    _seed(store, "recent", status="expired", state_reason="console_429_threshold_exceeded",
          usage_use_count="10", ext={"expired_at": NOW - 1})
    _seed(store, "lowuse", status="expired", state_reason="console_429_threshold_exceeded",
          usage_use_count="5", ext={"expired_at": NOW - 2 * HOUR})
    _seed(store, "other", status="expired", state_reason="unauthorized",
          usage_use_count="10", ext={"expired_at": NOW - 2 * HOUR})

    repo = RedisAccountRepository(store)
    assert asyncio.run(repo.recover_console_expired_accounts()) == 1

    recovered = store.hashes["accounts:record:old"]
    assert recovered["status"] == "active"
    assert recovered["state_reason"] == ""
    ext = json.loads(recovered["ext"])
    assert ext == {"keep": "me"}
    assert store.zsets["accounts:revision_log"] == {"old": 1.0}

    for untouched in ("recent", "lowuse", "other"):
        assert store.hashes[f"accounts:record:{untouched}"]["status"] == "expired"


def test_hash_round_trip():
    record = AccountRecord(token="tok", pool="super", tags=["a"],
                           ext={"email": "x@y"})
    record = record.with_quota_set(record.quota_set())
    raw = {k: v.encode() for k, v in record_to_hash(record, 7).items()}

    restored = hash_to_record("tok", raw)
    assert restored.token == "tok"
    assert restored.pool == "super"
    assert restored.tags == ["a"]
    assert restored.ext == {"email": "x@y"}
    assert restored.revision == 7
