"""Virtual-alias pool configuration parsing and normalisation."""

from __future__ import annotations
from dataclasses import dataclass
from typing import Any, Iterable
from . import registry


DEFAULT_STABLE_RATIO = 95


DEFAULT_DEGRADED_RATIO = 5


DEFAULT_AUTO_PROMOTE_AFTER_SEC = 8 * 60 * 60


DEFAULT_POOL_STRATEGY = "priority"


POOL_STRATEGIES = ("priority", "round_robin")


@dataclass(frozen=True)
class ModelPoolConfig:
    stable: tuple[str, ...]
    degraded: tuple[str, ...]
    stable_ratio: int = DEFAULT_STABLE_RATIO
    degraded_ratio: int = DEFAULT_DEGRADED_RATIO
    auto_promote_after_sec: int = DEFAULT_AUTO_PROMOTE_AFTER_SEC
    # ``priority`` walks the pool in list order and only falls through when a
    # model is cooling down; ``round_robin`` spreads traffic evenly.
    strategy: str = DEFAULT_POOL_STRATEGY

    @property
    def candidates(self) -> tuple[str, ...]:
        return (*self.stable, *self.degraded)

    def as_dict(self) -> dict[str, Any]:
        return {
            "stable": list(self.stable),
            "degraded": list(self.degraded),
            "stable_ratio": self.stable_ratio,
            "degraded_ratio": self.degraded_ratio,
            "auto_promote_after_sec": self.auto_promote_after_sec,
            "strategy": self.strategy,
        }


DEFAULT_ALIAS_CONFIG: dict[str, ModelPoolConfig] = {
    "FREE": ModelPoolConfig(
        stable=("grok-4.3-console",),
        degraded=("grok-4.20-0309-console",),
    ),
    "SUPER": ModelPoolConfig(
        stable=("grok-4.20-auto",),
        degraded=("grok-4.3-beta",),
    ),
}


def _as_model_list(value: object) -> list[str]:
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return []


def _unique(items: Iterable[str]) -> tuple[str, ...]:
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        name = str(item).strip()
        if name and name not in seen:
            result.append(name)
            seen.add(name)
    return tuple(result)


def _ratio(value: object, default: int) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def _duration_seconds(value: object, default: int) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def _strategy(value: object) -> str:
    name = str(value or "").strip().lower()
    return name if name in POOL_STRATEGIES else DEFAULT_POOL_STRATEGY


def _parse_pool(value: object) -> ModelPoolConfig:
    if isinstance(value, dict):
        stable = _unique(_as_model_list(value.get("stable")))
        degraded = _unique(
            item for item in _as_model_list(value.get("degraded")) if item not in stable
        )
        stable_ratio = _ratio(value.get("stable_ratio"), DEFAULT_STABLE_RATIO)
        degraded_ratio = _ratio(value.get("degraded_ratio"), DEFAULT_DEGRADED_RATIO)
        auto_promote_after_sec = _duration_seconds(
            value.get("auto_promote_after_sec"), DEFAULT_AUTO_PROMOTE_AFTER_SEC
        )
        strategy = _strategy(value.get("strategy"))
    else:
        # Backward compatibility: the old ordered array is treated as a stable
        # pool. Runtime 429 state can still move individual models to degraded.
        stable = _unique(_as_model_list(value))
        degraded = ()
        stable_ratio = DEFAULT_STABLE_RATIO
        degraded_ratio = DEFAULT_DEGRADED_RATIO
        auto_promote_after_sec = DEFAULT_AUTO_PROMOTE_AFTER_SEC
        strategy = DEFAULT_POOL_STRATEGY

    if stable_ratio + degraded_ratio <= 0:
        stable_ratio = DEFAULT_STABLE_RATIO
        degraded_ratio = DEFAULT_DEGRADED_RATIO

    return ModelPoolConfig(
        stable=stable,
        degraded=degraded,
        stable_ratio=stable_ratio,
        degraded_ratio=degraded_ratio,
        auto_promote_after_sec=auto_promote_after_sec,
        strategy=strategy,
    )


def _candidate_is_usable(_alias_name: str, candidate: str) -> bool:
    spec = registry.get(candidate)
    if not registry.is_usable(spec):
        return False
    return bool(spec.supported_in_api)


def _sanitize_pool(alias_name: str, config: ModelPoolConfig) -> ModelPoolConfig:
    stable = _unique(
        candidate
        for candidate in config.stable
        if _candidate_is_usable(alias_name, candidate)
    )
    degraded = _unique(
        candidate
        for candidate in config.degraded
        if candidate not in stable and _candidate_is_usable(alias_name, candidate)
    )
    return ModelPoolConfig(
        stable=stable,
        degraded=degraded,
        stable_ratio=config.stable_ratio,
        degraded_ratio=config.degraded_ratio,
        auto_promote_after_sec=config.auto_promote_after_sec,
        strategy=config.strategy,
    )
