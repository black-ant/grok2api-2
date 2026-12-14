"""Alias runtime state: promotion, cooldown, pool selection."""

from __future__ import annotations
from dataclasses import dataclass, field
from math import gcd
from threading import RLock
from time import monotonic, time
from typing import Any
from . import registry
from .spec import ModelSpec

from .alias_config import DEFAULT_DEGRADED_RATIO, DEFAULT_STABLE_RATIO, ModelPoolConfig, _candidate_is_usable, _unique


@dataclass(frozen=True)
class ModelResolution:
    """Resolved model request.

    ``requested_model`` is the client-facing value. ``model`` and ``spec`` are
    the real model selected for downstream routing. ``pool`` records the runtime
    pool used for this request so callers can include it in request diagnostics.
    """

    requested_model: str
    model: str
    spec: ModelSpec
    is_virtual: bool
    candidates: tuple[str, ...] = ()
    pool: str = "stable"
    candidate_pools: tuple[tuple[str, str], ...] = ()


@dataclass(slots=True)
class _AliasRuntime:
    signature: tuple[Any, ...]
    dispatch_cursor: int = 0
    stable_cursor: int = 0
    degraded_cursor: int = 0
    promoted: set[str] = field(default_factory=set)
    demoted: set[str] = field(default_factory=set)
    started_at: float = field(default_factory=time)
    selection_count: int = 0
    stable_requests: int = 0
    degraded_requests: int = 0
    model_requests: dict[str, int] = field(default_factory=dict)
    model_last_used_at: dict[str, float] = field(default_factory=dict)
    degraded_since: dict[str, float] = field(default_factory=dict)
    penalty_levels: dict[str, int] = field(default_factory=dict)
    recent_routes: list[dict[str, Any]] = field(default_factory=list)
    pool_event_count: int = 0
    pool_events: list[dict[str, Any]] = field(default_factory=list)


_ROUTING_LOCK = RLock()


_RUNTIMES: dict[str, _AliasRuntime] = {}


_MAX_POOL_EVENTS = 50


def _runtime_for(alias_name: str, config: ModelPoolConfig) -> _AliasRuntime:
    signature = (
        config.stable,
        config.degraded,
        config.stable_ratio,
        config.degraded_ratio,
        config.auto_promote_after_sec,
        config.strategy,
    )
    runtime = _RUNTIMES.get(alias_name)
    if runtime is None or runtime.signature != signature:
        runtime = _AliasRuntime(signature=signature)
        runtime.degraded_since = dict.fromkeys(config.degraded, monotonic())
        _RUNTIMES[alias_name] = runtime
    return runtime


def _effective_pools(
    config: ModelPoolConfig,
    runtime: _AliasRuntime,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    stable = [
        candidate
        for candidate in config.stable
        if candidate not in runtime.demoted
    ]
    stable.extend(
        candidate
        for candidate in config.degraded
        if candidate in runtime.promoted and candidate not in runtime.demoted
    )

    degraded = [
        candidate
        for candidate in config.degraded
        if candidate not in runtime.promoted
    ]
    degraded.extend(
        candidate
        for candidate in config.stable
        if candidate in runtime.demoted and candidate not in degraded
    )
    return _unique(stable), _unique(degraded)


def _candidate_is_available(
    candidate: str,
    *,
    available_pools: frozenset[str] | None,
    is_available,
    blocked: frozenset[str],
    allow_blocked: bool,
    ignore_pool_availability: bool = False,
) -> bool:
    if candidate in blocked and not allow_blocked:
        return False
    spec = registry.get(candidate)
    if not registry.is_usable(spec):
        return False
    if (
        not ignore_pool_availability
        and available_pools is not None
        and is_available is not None
        and not is_available(spec, available_pools)
    ):
        return False
    return True


def _pick_from_pool(
    candidates: tuple[str, ...],
    *,
    cursor: int,
    runtime: _AliasRuntime,
    cursor_name: str,
    available_pools: frozenset[str] | None,
    is_available,
    blocked: frozenset[str],
    allow_blocked: bool,
    ignore_pool_availability: bool = False,
    advance: bool,
) -> tuple[str, int] | None:
    if not candidates:
        return None
    for offset in range(len(candidates)):
        index = (cursor + offset) % len(candidates)
        candidate = candidates[index]
        if _candidate_is_available(
            candidate,
            available_pools=available_pools,
            is_available=is_available,
            blocked=blocked,
            allow_blocked=allow_blocked,
            ignore_pool_availability=ignore_pool_availability,
        ):
            if advance:
                setattr(runtime, cursor_name, (index + 1) % len(candidates))
            return candidate, index
    return None


def _routing_weights(config: ModelPoolConfig) -> tuple[int, int]:
    stable_ratio = config.stable_ratio
    degraded_ratio = config.degraded_ratio
    divisor = gcd(stable_ratio, degraded_ratio)
    if divisor <= 0:
        return DEFAULT_STABLE_RATIO, DEFAULT_DEGRADED_RATIO
    return stable_ratio // divisor, degraded_ratio // divisor


def _record_selection(
    runtime: _AliasRuntime,
    *,
    model_name: str,
    pool_name: str,
    advance: bool,
) -> None:
    if not advance:
        return
    selected_at = time()
    runtime.selection_count += 1
    if pool_name == "degraded":
        runtime.degraded_requests += 1
    else:
        runtime.stable_requests += 1
    runtime.model_requests[model_name] = runtime.model_requests.get(model_name, 0) + 1
    runtime.model_last_used_at[model_name] = selected_at
    runtime.recent_routes.append(
        {
            "sequence": runtime.selection_count,
            "model": model_name,
            "pool": pool_name,
            "at": selected_at,
        }
    )
    if len(runtime.recent_routes) > 30:
        del runtime.recent_routes[:-30]


def _record_pool_event(
    runtime: _AliasRuntime,
    *,
    model_name: str,
    action: str,
    from_pool: str,
    to_pool: str,
    reason: str | None = None,
    level: int | None = None,
) -> None:
    runtime.pool_event_count += 1
    event = {
        "sequence": runtime.pool_event_count,
        "model": model_name,
        "action": action,
        "from_pool": from_pool,
        "to_pool": to_pool,
        "at": time(),
    }
    if reason:
        event["reason"] = reason
    if level is not None:
        event["level"] = level
    runtime.pool_events.append(event)
    if len(runtime.pool_events) > _MAX_POOL_EVENTS:
        del runtime.pool_events[:-_MAX_POOL_EVENTS]


def _promote_runtime_model(
    runtime: _AliasRuntime,
    config: ModelPoolConfig,
    model_name: str,
    *,
    reason: str,
) -> bool:
    was_demoted = model_name in runtime.demoted
    was_promoted = model_name in runtime.promoted
    if not was_demoted and model_name not in config.degraded:
        return False
    if was_demoted:
        runtime.demoted.discard(model_name)
    if model_name in config.degraded and not was_promoted:
        runtime.promoted.add(model_name)
    if not was_demoted and (model_name not in config.degraded or was_promoted):
        return False
    runtime.degraded_since.pop(model_name, None)
    _record_pool_event(
        runtime,
        model_name=model_name,
        action="promote",
        from_pool="degraded",
        to_pool="stable",
        reason=reason,
    )
    return True


def _promote_expired_models(
    config: ModelPoolConfig,
    runtime: _AliasRuntime,
) -> None:
    threshold = config.auto_promote_after_sec
    if threshold <= 0:
        return
    from .cooldown import reset_model_penalty

    now = monotonic()
    _, degraded = _effective_pools(config, runtime)
    for model_name in degraded:
        degraded_since = runtime.degraded_since.get(model_name)
        if degraded_since is None:
            runtime.degraded_since[model_name] = now
            continue
        if now - degraded_since < threshold:
            continue
        _promote_runtime_model(runtime, config, model_name, reason="time")
        runtime.penalty_levels.pop(model_name, None)
        reset_model_penalty(model_name)


def _restore_cooled_models(
    config: ModelPoolConfig,
    runtime: _AliasRuntime,
    *,
    blocked: frozenset[str] | set[str],
) -> None:
    """Return a demoted stable model to its configured spot once cooling ends.

    ``blocked`` already keeps a cooling model out of rotation, so the pool
    demotion must not outlive the cooldown.  Leaving it in the degraded pool
    means ``priority`` never tests the head candidate again until the 5% probe
    happens to land on it or ``auto_promote_after_sec`` (8 h by default)
    elapses, so one rate limit can pin all traffic to the last healthy model.
    """

    for model_name in tuple(runtime.demoted):
        if model_name in blocked or model_name not in config.stable:
            continue
        _promote_runtime_model(runtime, config, model_name, reason="cooldown")


def _select_virtual_candidate(
    alias_name: str,
    config: ModelPoolConfig,
    *,
    available_pools: frozenset[str] | None,
    is_available,
    blocked: frozenset[str],
    advance: bool,
) -> tuple[str, ModelSpec, tuple[str, ...], str, tuple[tuple[str, str], ...]] | None:
    with _ROUTING_LOCK:
        runtime = _runtime_for(alias_name, config)
        _promote_expired_models(config, runtime)
        _restore_cooled_models(config, runtime, blocked=blocked)
        stable, degraded = _effective_pools(config, runtime)
        stable_weight, degraded_weight = _routing_weights(config)
        total_weight = stable_weight + degraded_weight
        slot = runtime.dispatch_cursor % total_weight if total_weight else 0
        preferred_pool = (
            "stable"
            if slot < stable_weight or not degraded
            else "degraded"
        )
        if advance:
            runtime.dispatch_cursor = (runtime.dispatch_cursor + 1) % max(total_weight, 1)

        pools = (
            ("stable", stable, runtime.stable_cursor, "stable_cursor"),
            ("degraded", degraded, runtime.degraded_cursor, "degraded_cursor"),
        )
        ordered_pools = sorted(
            pools,
            key=lambda item: 0 if item[0] == preferred_pool else 1,
        )
        # ``priority`` always starts from the head of the pool and falls through
        # in list order; the round-robin cursors stay untouched.
        use_priority = config.strategy != "round_robin"

        selected: tuple[str, str] | None = None
        for pool_name, candidates, cursor, cursor_name in ordered_pools:
            picked = _pick_from_pool(
                candidates,
                cursor=0 if use_priority else cursor,
                runtime=runtime,
                cursor_name=cursor_name,
                available_pools=available_pools,
                is_available=is_available,
                blocked=blocked,
                allow_blocked=False,
                advance=False if use_priority else advance,
            )
            if picked is not None:
                selected = picked[0], pool_name
                break

        if selected is None:
            # If the account snapshot is unavailable, ignore pool availability,
            # but never bypass a model cooldown.
            for pool_name, candidates, cursor, cursor_name in ordered_pools:
                picked = _pick_from_pool(
                    candidates,
                    cursor=0 if use_priority else cursor,
                    runtime=runtime,
                    cursor_name=cursor_name,
                    available_pools=available_pools,
                    is_available=is_available,
                    blocked=blocked,
                    allow_blocked=False,
                    ignore_pool_availability=True,
                    advance=False if use_priority else advance,
                )
                if picked is not None:
                    selected = picked[0], pool_name
                    break

        if selected is None:
            return None

        candidate, pool_name = selected
        spec = registry.get(candidate)
        if spec is None or not spec.enabled:
            return None
        _record_selection(
            runtime,
            model_name=candidate,
            pool_name=pool_name,
            advance=advance,
        )
        candidate_pools = tuple((model, "stable") for model in stable) + tuple(
            (model, "degraded") for model in degraded
        )
        return candidate, spec, (*stable, *degraded), pool_name, candidate_pools


def fallback_candidates(resolution: ModelResolution) -> tuple[str, ...]:
    """Return other compatible candidates in effective pool priority order."""

    if not resolution.is_virtual:
        return ()

    result: list[str] = []
    seen: set[str] = {resolution.model}
    alias_name = getattr(resolution, "requested_model", "")
    for candidate in resolution.candidates:
        if candidate in seen:
            continue
        spec = registry.get(candidate)
        if (
            spec is not None
            and _candidate_is_usable(alias_name, candidate)
            and spec.capability == resolution.spec.capability
        ):
            result.append(candidate)
            seen.add(candidate)
    return tuple(result)


def fallback_candidate_pools(resolution: ModelResolution) -> dict[str, str]:
    """Return effective pool names for compatible fallback candidates."""
    if not resolution.is_virtual:
        return {}
    allowed = set(fallback_candidates(resolution))
    return {
        model: pool
        for model, pool in resolution.candidate_pools
        if model in allowed
    }


def reset_runtime_state() -> None:
    with _ROUTING_LOCK:
        _RUNTIMES.clear()
