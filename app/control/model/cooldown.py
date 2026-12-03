"""Process-local model health state with graded failure penalties.

Every blameworthy upstream failure charges the model's penalty ledger:

* level 1 — moved to the degraded probe pool with one base cooldown;
* level 2 — cooldown doubles, still probing through the degraded pool;
* level 3 — breaker: cooldown jumps to the configured maximum.

The level lives apart from the cooldown state, so a successful probe clears the
block immediately while the accumulated penalty decays one step at a time.
Rate limits (429) charge a level immediately; other model-side failures only
after ``failure_threshold`` consecutive occurrences.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import random
from threading import RLock
from time import monotonic, time


PENALTY_MAX_LEVEL = 3
DEFAULT_FAILURE_THRESHOLD = 2


class ModelAdmission(str, Enum):
    """Admission result for a model request."""

    NORMAL = "normal"
    PROBE = "probe"
    BLOCKED = "blocked"


@dataclass(slots=True)
class _ModelState:
    consecutive_failures: int = 0
    consecutive_rate_limits: int = 0
    pending_failures: int = 0
    cooldown_until: float = 0.0
    probe_in_flight: bool = False
    last_rate_limited_at: float = 0.0
    last_failure_at: float = 0.0
    last_status: int | None = None


_LOCK = RLock()
# Cooldown / probe state; disappears once the model answers successfully.
_STATES: dict[str, _ModelState] = {}
# Graded penalty ledger; outlives a single cooldown window.
_LEVELS: dict[str, int] = {}
_STREAKS: dict[str, int] = {}
_BACKOFF: dict[str, float] = {}


def _normalize(model_name: str) -> str:
    return str(model_name or "").strip()


def _configured_max(seconds: float, max_cooldown_sec: int | float | None) -> float:
    if max_cooldown_sec is None or float(max_cooldown_sec) <= 0:
        return seconds
    return max(seconds, float(max_cooldown_sec))


def _charge_level(name: str) -> int:
    level = min(PENALTY_MAX_LEVEL, _LEVELS.get(name, 0) + 1)
    _LEVELS[name] = level
    _STREAKS.pop(name, None)
    return level


def _schedule_cooldown(
    name: str,
    state: _ModelState,
    *,
    level: int,
    cooldown_sec: int | float,
    max_cooldown_sec: int | float | None,
    retry_after_sec: int | float | None,
    jitter_ratio: int | float,
) -> float:
    seconds = max(0.0, float(cooldown_sec))
    ceiling = _configured_max(seconds, max_cooldown_sec)
    exponent = min(level - 1, 30)
    delay = min(ceiling, seconds * (2.0**exponent)) if seconds > 0 else 0.0
    ratio = max(0.0, float(jitter_ratio))
    if delay > 0 and ratio > 0:
        delay = min(ceiling, delay + random.uniform(0.0, delay * ratio))
    if level >= PENALTY_MAX_LEVEL:
        # Breaker open: stop the ladder and wait out the full ceiling.
        delay = max(delay, ceiling)
    retry_after = max(0.0, float(retry_after_sec or 0.0))
    delay = max(delay, _BACKOFF.get(name, 0.0), retry_after)
    state.cooldown_until = max(state.cooldown_until, monotonic() + delay)
    state.probe_in_flight = False
    _BACKOFF[name] = delay
    return delay


def _demote(model_name: str, level: int) -> None:
    from .aliases import demote_model

    demote_model(model_name, level=level)


def blocked_models() -> frozenset[str]:
    now = monotonic()
    with _LOCK:
        return frozenset(
            name
            for name, state in _STATES.items()
            if state.cooldown_until > now or state.probe_in_flight
        )


def admit_model(model_name: str) -> ModelAdmission:
    """Allow normal traffic or reserve one recovery probe for a model."""
    name = _normalize(model_name)
    if not name:
        return ModelAdmission.NORMAL
    with _LOCK:
        state = _STATES.get(name)
        if state is None or state.cooldown_until <= 0.0:
            # Pending failures below the charge threshold are not a cooldown;
            # they must never serialise traffic behind a single probe slot.
            return ModelAdmission.NORMAL
        now = monotonic()
        if state.cooldown_until > now or state.probe_in_flight:
            return ModelAdmission.BLOCKED
        state.probe_in_flight = True
        return ModelAdmission.PROBE


def mark_rate_limited(
    model_name: str,
    cooldown_sec: int | float,
    *,
    max_cooldown_sec: int | float | None = None,
    retry_after_sec: int | float | None = None,
    jitter_ratio: int | float = 0.0,
) -> float:
    """Record a 429 and charge one penalty level immediately."""
    name = _normalize(model_name)
    seconds = max(0.0, float(cooldown_sec))
    retry_after = max(0.0, float(retry_after_sec or 0.0))
    if not name:
        return 0.0
    if seconds <= 0 and retry_after <= 0:
        with _LOCK:
            _STATES.pop(name, None)
            level = _charge_level(name)
        _demote(name, level)
        return 0.0

    with _LOCK:
        state = _STATES.setdefault(name, _ModelState())
        state.consecutive_failures += 1
        state.consecutive_rate_limits += 1
        state.pending_failures = 0
        state.last_failure_at = time()
        state.last_status = 429
        level = _charge_level(name)
        delay = _schedule_cooldown(
            name,
            state,
            level=level,
            cooldown_sec=cooldown_sec,
            max_cooldown_sec=max_cooldown_sec,
            retry_after_sec=retry_after,
            jitter_ratio=jitter_ratio,
        )
    _demote(name, level)
    return delay


def mark_model_failure(
    model_name: str,
    *,
    status: int | None = None,
    cooldown_sec: int | float,
    max_cooldown_sec: int | float | None = None,
    failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
    retry_after_sec: int | float | None = None,
    jitter_ratio: int | float = 0.0,
) -> int:
    """Record a non-429 model-side failure and return the current level.

    A single flaky 403/5xx only counts towards ``failure_threshold``; the level
    (and the pool demotion) only moves once consecutive failures reach it.
    """
    name = _normalize(model_name)
    if not name:
        return 0
    threshold = max(1, int(failure_threshold))
    with _LOCK:
        state = _STATES.setdefault(name, _ModelState())
        state.consecutive_failures += 1
        state.pending_failures += 1
        state.last_failure_at = time()
        state.last_status = status
        # Any failure breaks the consecutive-success streak, even when it is
        # still below the charge threshold.
        _STREAKS.pop(name, None)
        if state.pending_failures < threshold:
            return _LEVELS.get(name, 0)
        state.pending_failures = 0
        level = _charge_level(name)
        _schedule_cooldown(
            name,
            state,
            level=level,
            cooldown_sec=cooldown_sec,
            max_cooldown_sec=max_cooldown_sec,
            retry_after_sec=retry_after_sec,
            jitter_ratio=jitter_ratio,
        )
    _demote(name, level)
    return level


def model_penalty_level(model_name: str) -> int:
    """Return the current penalty level (0 means healthy)."""
    name = _normalize(model_name)
    if not name:
        return 0
    with _LOCK:
        return _LEVELS.get(name, 0)


def model_status_snapshot() -> dict[str, dict[str, int | float | bool | str | None]]:
    """Return live process-local degradation state for the admin UI."""
    now_monotonic = monotonic()
    now_wall = time()
    result: dict[str, dict[str, int | float | bool | str | None]] = {}
    with _LOCK:
        for name in sorted(set(_STATES) | set(_LEVELS)):
            level = _LEVELS.get(name, 0)
            state = _STATES.get(name)
            if state is None:
                result[name] = {
                    "status": "penalized",
                    "blocked": False,
                    "penalty_level": level,
                    "consecutive_failures": 0,
                    "consecutive_rate_limits": 0,
                    "cooldown_remaining_sec": 0.0,
                    "cooldown_until": None,
                    "last_delay_sec": round(_BACKOFF.get(name, 0.0), 1),
                    "last_rate_limited_at": None,
                    "last_failure_at": None,
                    "last_status": None,
                }
                continue
            remaining = max(0.0, state.cooldown_until - now_monotonic)
            if remaining > 0:
                status = "cooling"
            elif state.probe_in_flight:
                status = "probe"
            elif state.consecutive_failures > 0 or level > 0:
                status = "ready_probe"
            else:
                continue
            result[name] = {
                "status": status,
                "blocked": bool(remaining > 0 or state.probe_in_flight),
                "penalty_level": level,
                "consecutive_failures": state.consecutive_failures,
                "consecutive_rate_limits": state.consecutive_rate_limits,
                "cooldown_remaining_sec": round(remaining, 1),
                "cooldown_until": round(now_wall + remaining, 3) if remaining else None,
                "last_delay_sec": round(_BACKOFF.get(name, 0.0), 1),
                "last_rate_limited_at": state.last_rate_limited_at or None,
                "last_failure_at": state.last_failure_at or None,
                "last_status": state.last_status,
            }
    return result


def mark_model_success(model_name: str) -> None:
    """Clear the cooldown and walk the penalty level back one step.

    Level 1 recovers after a single success; deeper levels require consecutive
    successes. The pool promotion only happens once the ledger reaches zero.
    """
    name = _normalize(model_name)
    if not name:
        return
    promote = False
    with _LOCK:
        level = _LEVELS.get(name, 0)
        if level > 0:
            streak = _STREAKS.get(name, 0) + 1
            required = 1 if level <= 1 else 2
            if streak >= required:
                streak = 0
                level -= 1
                if level > 0:
                    _BACKOFF[name] = _BACKOFF.get(name, 0.0) / 2.0
            if level > 0:
                _LEVELS[name] = level
                _STREAKS[name] = streak
            else:
                _LEVELS.pop(name, None)
                _STREAKS.pop(name, None)
                _BACKOFF.pop(name, None)
                promote = True
        else:
            promote = True
        _STATES.pop(name, None)
    if promote:
        from .aliases import promote_model

        promote_model(name)


def release_probe(model_name: str) -> None:
    """Release a probe reservation after a non-rate-limit failure."""
    name = _normalize(model_name)
    if not name:
        return
    with _LOCK:
        state = _STATES.get(name)
        if state is not None:
            state.probe_in_flight = False


def reset_model_penalty(model_name: str) -> None:
    """Forget a model's penalty level without touching its pool placement."""
    name = _normalize(model_name)
    if not name:
        return
    with _LOCK:
        _LEVELS.pop(name, None)
        _STREAKS.pop(name, None)
        _BACKOFF.pop(name, None)


def clear_rate_limit(model_name: str) -> None:
    """Backward-compatible alias for clearing model failure state."""
    mark_model_success(model_name)


def reset_rate_limits() -> None:
    with _LOCK:
        _STATES.clear()
        _LEVELS.clear()
        _STREAKS.clear()
        _BACKOFF.clear()
    from .aliases import reset_runtime_state

    reset_runtime_state()


__all__ = [
    "DEFAULT_FAILURE_THRESHOLD",
    "PENALTY_MAX_LEVEL",
    "ModelAdmission",
    "admit_model",
    "blocked_models",
    "clear_rate_limit",
    "mark_model_failure",
    "mark_model_success",
    "mark_rate_limited",
    "model_penalty_level",
    "model_status_snapshot",
    "release_probe",
    "reset_model_penalty",
    "reset_rate_limits",
]
