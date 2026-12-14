from __future__ import annotations
from time import monotonic, time
from typing import Any
from app.platform.config.snapshot import get_config
from . import registry

from .alias_config import DEFAULT_ALIAS_CONFIG, DEFAULT_AUTO_PROMOTE_AFTER_SEC, DEFAULT_DEGRADED_RATIO, DEFAULT_POOL_STRATEGY, DEFAULT_STABLE_RATIO, ModelPoolConfig, POOL_STRATEGIES, _candidate_is_usable, _parse_pool, _sanitize_pool
from .alias_selection import ModelResolution, _ROUTING_LOCK, _effective_pools, _promote_expired_models, _promote_runtime_model, _record_pool_event, _restore_cooled_models, _runtime_for, _select_virtual_candidate, fallback_candidate_pools, fallback_candidates, reset_runtime_state


def alias_supported_in_api(alias_name: str) -> bool | None:
    """Return API availability for a virtual alias, or ``None`` for real models."""
    config = alias_configs().get(alias_name)
    if config is None:
        return None
    return any(_candidate_is_usable(alias_name, candidate) for candidate in config.candidates)


def is_resolution_usable(resolution: ModelResolution) -> bool:
    """Ensure a virtual alias resolved to a candidate matching its contract."""
    if not resolution.is_virtual:
        return True
    return _candidate_is_usable(resolution.requested_model, resolution.model)


def _raw_aliases() -> dict[str, object]:
    raw = get_config("models.aliases", {})
    return raw if isinstance(raw, dict) else {}


def alias_configs() -> dict[str, ModelPoolConfig]:
    """Return normalized stable/degraded pool configuration for each alias.

    Core aliases always have a fallback so an empty or partially cleared
    ``models.aliases`` cannot silently disable FREE/SUPER routing.
    """

    result: dict[str, ModelPoolConfig] = {}
    for virtual_model, value in _raw_aliases().items():
        name = str(virtual_model).strip()
        if name:
            result[name] = _sanitize_pool(name, _parse_pool(value))
    for name, default in DEFAULT_ALIAS_CONFIG.items():
        current = result.get(name)
        # An empty or fully unusable pool still reserves the core aliases, so a
        # cleared configuration cannot silently disable FREE/SUPER routing.
        # Models disabled through ``models.disabled`` are filtered again at
        # selection time, so the fallback never resurrects them.
        if current is None or not current.candidates:
            result[name] = default
    return result


def alias_config_map() -> dict[str, dict[str, Any]]:
    """Return the configured pool associations used by the admin API."""

    result: dict[str, dict[str, Any]] = {}
    for virtual_model, pool in _raw_aliases().items():
        name = str(virtual_model).strip()
        if name:
            result[name] = _parse_pool(pool).as_dict()
    for name, default in DEFAULT_ALIAS_CONFIG.items():
        result.setdefault(name, default.as_dict())
    return result


def normalize_alias_config(value: object) -> dict[str, dict[str, Any]]:
    """Normalize an admin payload without checking model availability."""

    if not isinstance(value, dict):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for virtual_model, pool in value.items():
        name = str(virtual_model).strip()
        if name:
            result[name] = _parse_pool(pool).as_dict()
    return result


def alias_map() -> dict[str, list[str]]:
    """Return each alias as one flattened candidate list for legacy callers."""

    return {
        name: list(config.candidates)
        for name, config in alias_configs().items()
    }


def is_virtual_model(model_name: str) -> bool:
    return model_name in alias_configs()


def resolve(
    model_name: str,
    *,
    available_pools: frozenset[str] | None = None,
    is_available=None,
    blocked_model_names: frozenset[str] | None = None,
    advance: bool = True,
) -> ModelResolution | None:
    """Resolve a client model name using weighted pool and round-robin routing.

    Structured aliases use a deterministic 95/5 weighted schedule by default.
    The selected pool then round-robins its eligible models. Legacy ordered
    arrays are treated as stable candidates and remain fully supported.
    """

    configs = alias_configs()
    config = configs.get(model_name)
    if config is not None:
        if blocked_model_names is None:
            from .cooldown import blocked_models

            blocked = blocked_models()
        else:
            blocked = blocked_model_names
        selected = _select_virtual_candidate(
            model_name,
            config,
            available_pools=available_pools,
            is_available=is_available,
            blocked=blocked,
            advance=advance,
        )
        if selected is None:
            return None
        candidate, spec, candidates, pool_name, candidate_pools = selected
        return ModelResolution(
            model_name,
            candidate,
            spec,
            True,
            candidates,
            pool_name,
            candidate_pools,
        )

    spec = registry.get(model_name)
    if not registry.is_usable(spec):
        return None
    return ModelResolution(model_name, model_name, spec, False, ())


def list_virtual_models(
    *,
    available_pools: frozenset[str] | None = None,
    is_available=None,
) -> list[ModelResolution]:
    """Return configured virtual models without consuming routing capacity."""

    items: list[ModelResolution] = []
    for virtual_model in alias_configs():
        resolved = resolve(
            virtual_model,
            available_pools=available_pools,
            is_available=is_available,
            advance=False,
        )
        if resolved is not None:
            items.append(resolved)
    return items


def promote_model(model_name: str) -> None:
    """Move a successfully probed degraded model into its stable pool."""

    name = str(model_name or "").strip()
    if not name:
        return
    from .cooldown import model_penalty_level

    if model_penalty_level(name) > 0:
        # Still serving its penalty: the pool placement stays where it is.
        return
    configs = alias_configs()
    with _ROUTING_LOCK:
        for alias_name, config in configs.items():
            runtime = _runtime_for(alias_name, config)
            if name in runtime.demoted:
                runtime.demoted.discard(name)
                runtime.penalty_levels.pop(name, None)
                runtime.degraded_since.pop(name, None)
                _record_pool_event(
                    runtime,
                    model_name=name,
                    action="promote",
                    from_pool="degraded",
                    to_pool="stable",
                    reason="success",
                    level=0,
                )
                continue
            _promote_runtime_model(runtime, config, name, reason="success")


def demote_model(model_name: str, *, level: int = 1) -> None:
    """Move a penalised stable model into the degraded probe pool."""

    name = str(model_name or "").strip()
    if not name:
        return
    configs = alias_configs()
    with _ROUTING_LOCK:
        for alias_name, config in configs.items():
            if name not in config.stable and name not in config.degraded:
                continue
            runtime = _runtime_for(alias_name, config)
            runtime.penalty_levels[name] = int(level)
            was_promoted = name in runtime.promoted
            was_demoted = name in runtime.demoted
            if was_promoted:
                runtime.promoted.discard(name)
            newly_demoted = name in config.stable and not was_demoted
            if newly_demoted:
                runtime.demoted.add(name)
            if was_promoted or newly_demoted:
                # Every fresh demotion restarts the auto-promotion window so
                # that repeated failures extend the punishment.
                runtime.degraded_since[name] = monotonic()
                _record_pool_event(
                    runtime,
                    model_name=name,
                    action="demote",
                    from_pool="stable" if name in config.stable else "degraded",
                    to_pool="degraded",
                    reason="penalty",
                    level=int(level),
                )
            elif was_demoted:
                # Already serving a penalty: extend the window without flooding
                # the event ring with degraded → degraded entries.
                runtime.degraded_since[name] = monotonic()


def routing_snapshot() -> dict[str, Any]:
    """Return process-local routing counters for the admin monitor page."""

    configs = alias_configs()
    aliases: list[dict[str, Any]] = []
    from .cooldown import blocked_models, model_penalty_level

    with _ROUTING_LOCK:
        for alias_name, config in configs.items():
            runtime = _runtime_for(alias_name, config)
            _promote_expired_models(config, runtime)
            _restore_cooled_models(config, runtime, blocked=blocked_models())
            stable, degraded = _effective_pools(config, runtime)
            total = runtime.selection_count
            ratio_total = config.stable_ratio + config.degraded_ratio
            stable_target = (
                round(config.stable_ratio * 100 / ratio_total, 1)
                if ratio_total
                else 0
            )
            degraded_target = (
                round(config.degraded_ratio * 100 / ratio_total, 1)
                if ratio_total
                else 0
            )
            model_pool = {
                model: "stable"
                for model in stable
            }
            model_pool.update({model: "degraded" for model in degraded})
            model_ids = (*stable, *degraded)
            models = []
            for model in model_ids:
                requests = runtime.model_requests.get(model, 0)
                # The ledger in cooldown is the source of truth: it decays on
                # success while ``penalty_levels`` only records the level the
                # model had when it was demoted.
                penalty_level = model_penalty_level(model)
                auto_promote_remaining_sec = None
                if model_pool[model] == "degraded" and config.auto_promote_after_sec > 0:
                    degraded_since = runtime.degraded_since.get(model)
                    if degraded_since is not None:
                        auto_promote_remaining_sec = round(
                            max(
                                0.0,
                                config.auto_promote_after_sec
                                - (monotonic() - degraded_since),
                            ),
                            1,
                        )
                models.append(
                    {
                        "id": model,
                        "pool": model_pool[model],
                        "penalty_level": penalty_level,
                        "requests": requests,
                        "share": round(requests * 100 / total, 1) if total else 0,
                        "last_used_at": runtime.model_last_used_at.get(model),
                        "auto_promote_remaining_sec": auto_promote_remaining_sec,
                    }
                )
            aliases.append(
                {
                    "name": alias_name,
                    "strategy": config.strategy,
                    "target": {
                        "stable": stable_target,
                        "degraded": degraded_target,
                    },
                    "configured": config.as_dict(),
                    "auto_promote_after_sec": config.auto_promote_after_sec,
                    "effective": {
                        "stable": list(stable),
                        "degraded": list(degraded),
                    },
                    "stats": {
                        "total": total,
                        "stable": runtime.stable_requests,
                        "degraded": runtime.degraded_requests,
                        "stable_share": round(
                            runtime.stable_requests * 100 / total, 1
                        )
                        if total
                        else 0,
                        "degraded_share": round(
                            runtime.degraded_requests * 100 / total, 1
                        )
                        if total
                        else 0,
                        "started_at": runtime.started_at,
                    },
                    "models": models,
                    "recent": list(reversed(runtime.recent_routes)),
                    "pool_events": list(reversed(runtime.pool_events)),
                }
            )
    return {"generated_at": time(), "aliases": aliases}


__all__ = [
    "DEFAULT_ALIAS_CONFIG",
    "DEFAULT_AUTO_PROMOTE_AFTER_SEC",
    "DEFAULT_DEGRADED_RATIO",
    "DEFAULT_POOL_STRATEGY",
    "DEFAULT_STABLE_RATIO",
    "POOL_STRATEGIES",
    "ModelPoolConfig",
    "ModelResolution",
    "alias_supported_in_api",
    "alias_config_map",
    "alias_configs",
    "alias_map",
    "demote_model",
    "fallback_candidate_pools",
    "fallback_candidates",
    "is_virtual_model",
    "is_resolution_usable",
    "list_virtual_models",
    "normalize_alias_config",
    "promote_model",
    "reset_runtime_state",
    "resolve",
    "routing_snapshot",
]

