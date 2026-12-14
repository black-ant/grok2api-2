"""Model control tests: disable / enable / remove-from-mapping."""

from __future__ import annotations

from copy import deepcopy
import unittest
from unittest.mock import patch

from app.control.model import aliases, registry
from app.platform.errors import ValidationError
from app.products.web.admin import (
    ModelControlRequest,
    _aliases_with_empty_pool,
    _remove_model_from_aliases,
    control_model,
)


def _merge(target: dict, patch_data: dict) -> None:
    for key, value in patch_data.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            _merge(target[key], value)
        else:
            target[key] = deepcopy(value)


class _FakeConfig:
    def __init__(self, data: dict) -> None:
        self.data = data

    async def load(self) -> None:
        return None

    async def update(self, patch_data: dict) -> None:
        _merge(self.data, patch_data)

    def get_list(self, key: str, default=None) -> list:
        node = self.data
        for part in key.split("."):
            node = node.get(part) if isinstance(node, dict) else None
            if node is None:
                return list(default or [])
        return list(node) if isinstance(node, list) else list(default or [])


class RegistryAccessTierTests(unittest.TestCase):
    def test_access_tier_matches_pool_support(self) -> None:
        cases = {
            "grok-chat-fast": "free",
            "grok-4.20-fast": "free",
            "grok-4.3-console": "free",
            "grok-imagine-image-lite": "free",
            "grok-chat-auto": "super",
            "grok-chat-heavy": "heavy",
            "grok-imagine-image-edit": "super",
            "grok-4.7": "unavailable",
            "grok-composer-2.5-fast": "unavailable",
        }
        for name, expected in cases.items():
            with self.subTest(model=name):
                spec = registry.get(name)
                self.assertIsNotNone(spec)
                self.assertEqual(registry.access_tier(spec), expected)

    def test_access_note_matches_tier(self) -> None:
        self.assertEqual(
            registry.access_note(registry.get("grok-chat-fast")),
            "免费账号可用",
        )
        self.assertEqual(
            registry.access_note(registry.get("grok-chat-auto")),
            "需要 Super 订阅账号",
        )
        self.assertEqual(
            registry.access_note(registry.get("grok-4.7")),
            "无本地网关或当前版本不支持",
        )


class RegistryDisableTests(unittest.TestCase):
    def test_disabled_models_disappear_from_registry_lists(self) -> None:
        disabled = ["grok-4.3-console"]
        with patch(
            "app.platform.config.snapshot.get_config",
            side_effect=lambda key, default=None: disabled if key == "models.disabled" else default,
        ):
            self.assertTrue(registry.is_disabled("grok-4.3-console"))
            self.assertFalse(registry.is_disabled("grok-4.20-0309-console"))
            listed = {spec.model_name for spec in registry.list_enabled()}
            self.assertNotIn("grok-4.3-console", listed)
            self.assertIn("grok-4.20-0309-console", listed)

    def test_alias_routing_skips_disabled_candidates(self) -> None:
        disabled = ["grok-4.3-console"]
        with (
            patch.object(aliases, "get_config", return_value={}),
            patch(
                "app.platform.config.snapshot.get_config",
                side_effect=lambda key, default=None: disabled if key == "models.disabled" else default,
            ),
        ):
            aliases.reset_runtime_state()
            resolved = aliases.resolve("FREE")

        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.model, "grok-4.20-0309-console")
        aliases.reset_runtime_state()


class MappingCleanupTests(unittest.TestCase):
    def test_remove_model_from_aliases_cleans_both_pools(self) -> None:
        aliases_cfg = {
            "FREE": {"stable": ["m-1", "m-2"], "degraded": ["m-3"]},
            "SUPER": {"stable": ["m-1"], "degraded": []},
        }

        removed = _remove_model_from_aliases(aliases_cfg, "m-1")

        self.assertEqual(removed, ["FREE", "SUPER"])
        self.assertEqual(aliases_cfg["FREE"]["stable"], ["m-2"])
        self.assertEqual(aliases_cfg["SUPER"]["stable"], [])

    def test_aliases_with_empty_pool_detects_the_last_candidate(self) -> None:
        aliases_cfg = {
            "FREE": {"stable": ["m-1"], "degraded": []},
            "SUPER": {"stable": ["m-2"], "degraded": ["m-3"]},
        }

        self.assertEqual(_aliases_with_empty_pool(aliases_cfg), [])

        _remove_model_from_aliases(aliases_cfg, "m-1")
        self.assertEqual(_aliases_with_empty_pool(aliases_cfg), ["FREE"])


class ControlModelEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def test_disable_then_enable_round_trips_the_config(self) -> None:
        fake = _FakeConfig({"models": {"disabled": []}})
        with (
            patch("app.products.web.admin.models_admin.config", fake),
            patch("app.products.web.admin.models_admin.model_aliases.reset_runtime_state"),
        ):
            disabled = await control_model(
                ModelControlRequest(model="grok-4.3-console", action="disable")
            )
            self.assertEqual(disabled["disabled"], ["grok-4.3-console"])
            self.assertEqual(fake.data["models"]["disabled"], ["grok-4.3-console"])

            enabled = await control_model(
                ModelControlRequest(model="grok-4.3-console", action="enable")
            )
            self.assertEqual(enabled["disabled"], [])
            self.assertEqual(fake.data["models"]["disabled"], [])

    async def test_remove_mapping_drops_the_model_from_every_alias(self) -> None:
        state = {
            "FREE": {
                "stable": ["grok-4.3-console"],
                "degraded": ["grok-4.20-0309-console"],
                "stable_ratio": 95,
                "degraded_ratio": 5,
                "auto_promote_after_sec": 28800,
            }
        }
        fake = _FakeConfig({"models": {"aliases": deepcopy(state)}})
        with (
            patch("app.products.web.admin.models_admin.config", fake),
            patch(
                "app.products.web.admin.models_admin.model_aliases.alias_config_map",
                side_effect=lambda: deepcopy(fake.data["models"]["aliases"]),
            ),
            patch(
                "app.products.web.admin.models_admin.model_aliases.normalize_alias_config",
                side_effect=lambda value: deepcopy(value),
            ),
            patch("app.products.web.admin.models_admin.model_aliases.reset_runtime_state"),
        ):
            result = await control_model(
                ModelControlRequest(
                    model="grok-4.20-0309-console", action="remove_mapping"
                )
            )

        self.assertEqual(result["removed_aliases"], ["FREE"])
        self.assertEqual(
            fake.data["models"]["aliases"]["FREE"]["degraded"], []
        )
        self.assertEqual(
            fake.data["models"]["aliases"]["FREE"]["stable"], ["grok-4.3-console"]
        )

    async def test_remove_mapping_refuses_to_empty_an_alias(self) -> None:
        state = {
            "FREE": {
                "stable": ["grok-4.3-console"],
                "degraded": [],
                "stable_ratio": 95,
                "degraded_ratio": 5,
                "auto_promote_after_sec": 28800,
            }
        }
        fake = _FakeConfig({"models": {"aliases": deepcopy(state)}})
        with (
            patch("app.products.web.admin.models_admin.config", fake),
            patch(
                "app.products.web.admin.models_admin.model_aliases.alias_config_map",
                side_effect=lambda: deepcopy(state),
            ),
            patch(
                "app.products.web.admin.models_admin.model_aliases.normalize_alias_config",
                side_effect=lambda value: deepcopy(value),
            ),
            patch("app.products.web.admin.models_admin.model_aliases.reset_runtime_state"),
        ):
            with self.assertRaises(ValidationError):
                await control_model(
                    ModelControlRequest(
                        model="grok-4.3-console", action="remove_mapping"
                    )
                )

    async def test_remove_mapping_ignores_pre_existing_empty_alias(self) -> None:
        state = {
            "FREE": {
                "stable": ["grok-4.3-console", "grok-4.20-0309-console"],
                "degraded": [],
                "stable_ratio": 95,
                "degraded_ratio": 5,
                "auto_promote_after_sec": 28800,
            },
            "SUPER": {
                "stable": [],
                "degraded": [],
                "stable_ratio": 95,
                "degraded_ratio": 5,
                "auto_promote_after_sec": 28800,
            },
        }
        fake = _FakeConfig({"models": {"aliases": deepcopy(state)}})
        with (
            patch("app.products.web.admin.models_admin.config", fake),
            patch(
                "app.products.web.admin.models_admin.model_aliases.alias_config_map",
                side_effect=lambda: deepcopy(fake.data["models"]["aliases"]),
            ),
            patch(
                "app.products.web.admin.models_admin.model_aliases.normalize_alias_config",
                side_effect=lambda value: deepcopy(value),
            ),
            patch("app.products.web.admin.models_admin.model_aliases.reset_runtime_state"),
        ):
            result = await control_model(
                ModelControlRequest(
                    model="grok-4.20-0309-console", action="remove_mapping"
                )
            )

        self.assertEqual(result["removed_aliases"], ["FREE"])

    async def test_unknown_model_is_rejected(self) -> None:
        fake = _FakeConfig({"models": {"disabled": []}})
        with patch("app.products.web.admin.models_admin.config", fake):
            with self.assertRaises(ValidationError):
                await control_model(
                    ModelControlRequest(model="not-a-model", action="disable")
                )


if __name__ == "__main__":
    unittest.main()
