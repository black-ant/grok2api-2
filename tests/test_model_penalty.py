"""Graded model penalty ledger tests."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from app.control.model import aliases
from app.control.model.cooldown import (
    PENALTY_MAX_LEVEL,
    ModelAdmission,
    admit_model,
    blocked_models,
    mark_model_failure,
    mark_model_success,
    mark_rate_limited,
    model_penalty_level,
    model_status_snapshot,
    reset_rate_limits,
)
from app.platform.errors import UpstreamError
from app.products._model_fallback import note_model_failure, note_model_success

STABLE_MODEL = aliases.DEFAULT_ALIAS_CONFIG["FREE"].stable[0]


class _FakeConfig:
    """Minimal config view for fallback policy helpers."""

    def __init__(self, **values: object) -> None:
        self._values = values

    def get_bool(self, key: str, default: bool = False) -> bool:
        return bool(self._values.get(key, default))

    def get_int(self, key: str, default: int = 0) -> int:
        return int(self._values.get(key, default))

    def get_float(self, key: str, default: float = 0.0) -> float:
        return float(self._values.get(key, default))


def _free_alias_snapshot() -> dict:
    snapshot = aliases.routing_snapshot()
    return next(item for item in snapshot["aliases"] if item["name"] == "FREE")


class ModelPenaltyLedgerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._config_patch = patch.object(aliases, "get_config", return_value={})
        self._config_patch.start()
        reset_rate_limits()

    def tearDown(self) -> None:
        reset_rate_limits()
        self._config_patch.stop()

    def test_rate_limit_charges_level_and_blocks(self) -> None:
        mark_rate_limited(STABLE_MODEL, 60, max_cooldown_sec=600)

        self.assertEqual(model_penalty_level(STABLE_MODEL), 1)
        self.assertEqual(admit_model(STABLE_MODEL), ModelAdmission.BLOCKED)
        self.assertIn(STABLE_MODEL, _free_alias_snapshot()["effective"]["degraded"])

    def test_consecutive_rate_limits_reach_breaker_and_cap_cooldown(self) -> None:
        for _ in range(5):
            mark_rate_limited(STABLE_MODEL, 60, max_cooldown_sec=600)

        self.assertEqual(model_penalty_level(STABLE_MODEL), PENALTY_MAX_LEVEL)
        state = model_status_snapshot()[STABLE_MODEL]
        self.assertEqual(state["penalty_level"], PENALTY_MAX_LEVEL)
        self.assertGreaterEqual(float(state["cooldown_remaining_sec"] or 0), 600)
        events = _free_alias_snapshot()["pool_events"]
        # Only the first demotion moves the pool; later charges extend the
        # window without flooding the event ring.
        self.assertTrue(events)
        self.assertEqual({event.get("level") for event in events}, {1})

    def test_non_rate_failures_need_consecutive_occurrences(self) -> None:
        mark_model_failure(
            STABLE_MODEL,
            status=403,
            cooldown_sec=60,
            max_cooldown_sec=600,
            failure_threshold=2,
        )
        self.assertEqual(model_penalty_level(STABLE_MODEL), 0)

        mark_model_failure(
            STABLE_MODEL,
            status=403,
            cooldown_sec=60,
            max_cooldown_sec=600,
            failure_threshold=2,
        )
        self.assertEqual(model_penalty_level(STABLE_MODEL), 1)

    def test_below_threshold_failure_does_not_serialise_traffic(self) -> None:
        mark_model_failure(
            STABLE_MODEL,
            status=502,
            cooldown_sec=60,
            max_cooldown_sec=600,
            failure_threshold=2,
        )

        self.assertEqual(model_penalty_level(STABLE_MODEL), 0)
        self.assertEqual(admit_model(STABLE_MODEL), ModelAdmission.NORMAL)
        self.assertEqual(admit_model(STABLE_MODEL), ModelAdmission.NORMAL)
        self.assertEqual(blocked_models(), frozenset())

    def test_failure_breaks_the_success_streak(self) -> None:
        for _ in range(4):
            mark_rate_limited(STABLE_MODEL, 60, max_cooldown_sec=600)
        self.assertEqual(model_penalty_level(STABLE_MODEL), 3)

        mark_model_success(STABLE_MODEL)
        self.assertEqual(model_penalty_level(STABLE_MODEL), 3)

        mark_model_failure(
            STABLE_MODEL,
            status=502,
            cooldown_sec=60,
            max_cooldown_sec=600,
            failure_threshold=2,
        )
        mark_model_success(STABLE_MODEL)
        self.assertEqual(model_penalty_level(STABLE_MODEL), 3)

        mark_model_success(STABLE_MODEL)
        self.assertEqual(model_penalty_level(STABLE_MODEL), 2)

    def test_success_walks_the_level_back_step_by_step(self) -> None:
        for _ in range(4):
            mark_rate_limited(STABLE_MODEL, 60, max_cooldown_sec=600)
        self.assertEqual(model_penalty_level(STABLE_MODEL), PENALTY_MAX_LEVEL)

        # Level 2 and 3 need two consecutive successes per step.
        mark_model_success(STABLE_MODEL)
        self.assertEqual(model_penalty_level(STABLE_MODEL), 3)
        mark_model_success(STABLE_MODEL)
        self.assertEqual(model_penalty_level(STABLE_MODEL), 2)
        mark_model_success(STABLE_MODEL)
        self.assertEqual(model_penalty_level(STABLE_MODEL), 2)
        mark_model_success(STABLE_MODEL)
        self.assertEqual(model_penalty_level(STABLE_MODEL), 1)
        mark_model_success(STABLE_MODEL)
        self.assertEqual(model_penalty_level(STABLE_MODEL), 0)

        pools = {
            item["id"]: item["pool"] for item in _free_alias_snapshot()["models"]
        }
        self.assertEqual(pools[STABLE_MODEL], "stable")

    def test_account_level_failures_are_not_charged(self) -> None:
        cfg = _FakeConfig()
        blocked = UpstreamError(
            "blocked", status=403, body='{"error":"blocked-user"}'
        )
        note_model_failure(cfg, STABLE_MODEL, blocked)
        note_model_failure(cfg, STABLE_MODEL, blocked)

        self.assertEqual(model_penalty_level(STABLE_MODEL), 0)

    def test_consecutive_generic_403_failures_are_charged(self) -> None:
        cfg = _FakeConfig()
        forbidden = UpstreamError("forbidden", status=403, body="")

        note_model_failure(cfg, STABLE_MODEL, forbidden)
        self.assertEqual(model_penalty_level(STABLE_MODEL), 0)

        note_model_failure(cfg, STABLE_MODEL, forbidden)
        self.assertEqual(model_penalty_level(STABLE_MODEL), 1)

    def test_rate_limit_via_note_is_immediate(self) -> None:
        cfg = _FakeConfig()
        note_model_failure(
            cfg, STABLE_MODEL, UpstreamError("slow down", status=429)
        )

        self.assertEqual(model_penalty_level(STABLE_MODEL), 1)

    def test_zero_fallback_budget_disables_charging(self) -> None:
        cfg = _FakeConfig()
        note_model_failure(
            cfg,
            STABLE_MODEL,
            UpstreamError("slow down", status=429),
            fallback_budget=0,
        )

        self.assertEqual(model_penalty_level(STABLE_MODEL), 0)

    def test_note_success_recovers_level_one_in_a_single_step(self) -> None:
        cfg = _FakeConfig()
        note_model_failure(cfg, STABLE_MODEL, UpstreamError("boom", status=502))
        note_model_failure(cfg, STABLE_MODEL, UpstreamError("boom", status=502))
        self.assertEqual(model_penalty_level(STABLE_MODEL), 1)

        note_model_success(STABLE_MODEL)
        self.assertEqual(model_penalty_level(STABLE_MODEL), 0)


if __name__ == "__main__":
    unittest.main()
