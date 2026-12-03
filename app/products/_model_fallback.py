"""Shared policy for virtual-model fallback after upstream failures."""

from __future__ import annotations

from typing import Any

from app.control.model.cooldown import (
    DEFAULT_FAILURE_THRESHOLD,
    blocked_models,
    mark_model_failure,
    mark_model_success,
    mark_rate_limited,
    model_penalty_level,
)


def fallback_limit(config, candidates: tuple[str, ...], *, force_token: str | None = None) -> int:
    if force_token or not config.get_bool("features.auto_model_fallback", True):
        return 0
    configured = config.get_int("retry.model_fallback_max_retries", 5)
    return max(0, min(configured, len(candidates)))


def cooldown_seconds(config) -> int:
    return max(0, config.get_int("retry.model_fallback_cooldown_sec", 120))


def max_cooldown_seconds(config) -> int:
    configured = config.get_int("retry.model_fallback_max_cooldown_sec", 1800)
    return max(cooldown_seconds(config), configured)


def jitter_ratio(config) -> float:
    return max(0.0, config.get_float("retry.model_fallback_jitter_ratio", 0.1))


def failure_threshold(config) -> int:
    return max(1, config.get_int("retry.model_penalty_failure_threshold", DEFAULT_FAILURE_THRESHOLD))


def _is_blameworthy(exc: BaseException | None) -> bool:
    """Return whether the upstream failure should be charged to the model.

    Account-level rejections (invalid/blocked token) and request-level content
    refusals say nothing about the model's health, so they are never charged.
    """
    if exc is None:
        return False
    from app.dataplane.reverse.protocol.xai_usage import (
        is_content_refusal_error,
        is_invalid_credentials_error,
    )

    if is_invalid_credentials_error(exc) or is_content_refusal_error(exc):
        return False
    status = getattr(exc, "status", 0) or 0
    return status not in (400, 401, 404, 422)


def note_model_failure(
    config,
    model: str,
    exc: BaseException | None,
    *,
    fallback_budget: int = 1,
) -> int:
    """Charge the model penalty ledger for a model-side failure.

    Rate limits charge one level immediately; other failures (403/5xx/timeout)
    only charge after consecutive occurrences reach the configured threshold.
    Returns the penalty level after the charge.
    """
    if not model or fallback_budget <= 0 or not _is_blameworthy(exc):
        return model_penalty_level(model)
    status = getattr(exc, "status", 0) or None
    if status == 429:
        mark_rate_limited(
            model,
            cooldown_seconds(config),
            max_cooldown_sec=max_cooldown_seconds(config),
            retry_after_sec=getattr(exc, "retry_after_s", None),
            jitter_ratio=jitter_ratio(config),
        )
        return model_penalty_level(model)
    return mark_model_failure(
        model,
        status=status,
        cooldown_sec=cooldown_seconds(config),
        max_cooldown_sec=max_cooldown_seconds(config),
        failure_threshold=failure_threshold(config),
        jitter_ratio=jitter_ratio(config),
    )


def note_model_success(model: str) -> None:
    """Walk the model penalty level back after a successful response."""
    mark_model_success(model)


def next_fallback_candidate(
    candidates: tuple[str, ...],
    start_index: int,
    limit: int,
) -> tuple[int, str] | None:
    blocked = blocked_models()
    upper_bound = min(len(candidates), max(0, limit))
    for index in range(max(0, start_index), upper_bound):
        candidate = candidates[index]
        if candidate not in blocked:
            return index, candidate
    return None


def record_fallback(
    routing: dict[str, Any] | None,
    *,
    from_model: str,
    to_model: str,
    status: int,
) -> None:
    if routing is None:
        return
    history = routing.setdefault("model_fallbacks", [])
    if isinstance(history, list):
        history.append({"from": from_model, "to": to_model, "status": status})
    routing["resolved_model"] = to_model


__all__ = [
    "cooldown_seconds",
    "failure_threshold",
    "fallback_limit",
    "jitter_ratio",
    "max_cooldown_seconds",
    "next_fallback_candidate",
    "note_model_failure",
    "note_model_success",
    "record_fallback",
]
