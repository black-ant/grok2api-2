"""Admin model-mapping and model-control endpoints.."""

import asyncio
import uuid
from typing import Any, Literal
import orjson
from fastapi import APIRouter
from fastapi.responses import Response
from pydantic import BaseModel
from app.platform.config.snapshot import config
from app.platform.errors import ValidationError
from app.platform.logging.logger import logger
from app.control.model import aliases as model_aliases
from app.control.model.cooldown import model_status_snapshot
from app.control.model import registry as model_registry

from . import _TAG_ADMIN_SYSTEM
from .system import ConfigPatchRequest


router = APIRouter()


class ModelMappingAppendRequest(BaseModel):
    alias: str
    model: str


class ModelControlRequest(BaseModel):
    """Disable/enable a model or drop it from every virtual-model pool."""

    model: str
    action: Literal["disable", "enable", "remove_mapping"]


_MODEL_MAPPING_MUTATION_LOCK = asyncio.Lock()


def _append_model_to_alias(
    aliases: dict[str, dict[str, Any]],
    alias_name: str,
    model_name: str,
) -> bool:
    pool = aliases.setdefault(alias_name, {"stable": [], "degraded": []})
    if not isinstance(pool, dict):
        pool = {"stable": [], "degraded": []}
    stable = list(pool.get("stable") or [])
    degraded = list(pool.get("degraded") or [])
    if model_name in stable or model_name in degraded:
        return False
    pool["stable"] = [*stable, model_name]
    aliases[alias_name] = pool
    return True


def _alias_pool_snapshot(aliases: dict[str, Any]) -> dict[str, dict[str, list[str]]]:
    snapshot: dict[str, dict[str, list[str]]] = {}
    for alias_name, pool in aliases.items():
        if not isinstance(pool, dict):
            continue
        snapshot[str(alias_name)] = {
            "stable": list(pool.get("stable") or []),
            "degraded": list(pool.get("degraded") or []),
        }
    return snapshot


def _remove_model_from_aliases(
    aliases: dict[str, Any], model_name: str
) -> list[str]:
    """Drop *model_name* from every alias pool; return affected alias names."""

    removed: list[str] = []
    for alias_name, pool in aliases.items():
        if not isinstance(pool, dict):
            continue
        changed = False
        for key in ("stable", "degraded"):
            items = list(pool.get(key) or [])
            filtered = [str(item) for item in items if str(item) != model_name]
            if len(filtered) != len(items):
                pool[key] = filtered
                changed = True
        if changed:
            removed.append(str(alias_name))
    return removed


def _aliases_with_empty_pool(aliases: dict[str, Any]) -> list[str]:
    empty: list[str] = []
    for alias_name, pool in aliases.items():
        if not isinstance(pool, dict):
            continue
        if not (pool.get("stable") or pool.get("degraded")):
            empty.append(str(alias_name))
    return empty


@router.get("/debug/chat/models", tags=[_TAG_ADMIN_SYSTEM])
async def list_debug_chat_models():
    virtual_models = [
        {
            "id": resolved.requested_model,
            "name": resolved.requested_model,
            "pool": "virtual",
            "console": resolved.spec.is_console_chat(),
            "virtual": True,
            "resolved_model": resolved.model,
        }
        for resolved in model_aliases.list_virtual_models()
        if resolved.spec.is_chat() or resolved.spec.is_console_chat()
    ]
    models = [
        {
            "id": spec.model_name,
            "name": spec.public_name,
            "pool": spec.pool_name(),
            "console": spec.is_console_chat(),
            "virtual": False,
        }
        for spec in model_registry.list_enabled()
        if spec.is_chat() or spec.is_console_chat()
    ]
    return Response(
        content=orjson.dumps({"object": "list", "data": [*virtual_models, *models]}),
        media_type="application/json",
    )


@router.get("/model-mapping", tags=[_TAG_ADMIN_SYSTEM])
async def get_model_mapping():
    aliases = model_aliases.alias_config_map()
    degradation = model_status_snapshot()
    models = [
        {
            "id": spec.model_name,
            "name": spec.public_name,
            "pool": spec.pool_name(),
            "capability": int(spec.capability),
            "console": spec.is_console_chat(),
            "image": spec.is_image(),
            "image_edit": spec.is_image_edit(),
            "video": spec.is_video(),
            "chat": spec.is_chat(),
            "supported_in_api": bool(spec.supported_in_api),
            "availability_note": spec.availability_note,
            "access": model_registry.access_tier(spec),
            "access_note": model_registry.access_note(spec),
            "degradation": degradation.get(spec.model_name, {"status": "normal"}),
        }
        for spec in model_registry.list_enabled()
    ]
    return Response(
        content=orjson.dumps({
            "object": "model_mapping",
            "data": {
                "aliases": aliases,
                "models": models,
                "disabled": sorted(model_registry.disabled_models()),
            },
        }),
        media_type="application/json",
    )


@router.get("/model-routing", tags=[_TAG_ADMIN_SYSTEM])
async def get_model_routing():
    return Response(
        content=orjson.dumps({
            "object": "model_routing",
            "data": model_aliases.routing_snapshot(),
        }),
        media_type="application/json",
    )


@router.post("/model-mapping", tags=[_TAG_ADMIN_SYSTEM])
async def update_model_mapping(req: ConfigPatchRequest):
    patch = req.root
    aliases = patch.get("models", {}).get("aliases") if isinstance(patch, dict) else None
    if not isinstance(aliases, dict):
        raise ValidationError("models.aliases must be an object", param="models.aliases")

    mutation_id = uuid.uuid4().hex[:12]
    logger.info(
        "admin model mapping replace start: mutation_id={} aliases={}",
        mutation_id,
        _alias_pool_snapshot(aliases),
    )
    async with _MODEL_MAPPING_MUTATION_LOCK:
        normalized = model_aliases.normalize_alias_config(aliases)
        for alias_name, alias_cfg in model_aliases.alias_config_map().items():
            normalized.setdefault(alias_name, alias_cfg)

        await config.update({"models": {"aliases": normalized}})
        await config.load()
        model_aliases.reset_runtime_state()
        saved_aliases = model_aliases.alias_config_map()
    logger.info(
        "admin model mapping replace saved: mutation_id={} aliases={}",
        mutation_id,
        _alias_pool_snapshot(saved_aliases),
    )
    return {"status": "success", "message": "模型映射已更新", "mutation_id": mutation_id}


@router.post("/model-mapping/append", tags=[_TAG_ADMIN_SYSTEM])
async def append_model_mapping(req: ModelMappingAppendRequest):
    alias_name = req.alias.strip()
    model_name = req.model.strip()
    mutation_id = uuid.uuid4().hex[:12]
    async with _MODEL_MAPPING_MUTATION_LOCK:
        await config.load()
        aliases = model_aliases.alias_config_map()

        before_aliases = _alias_pool_snapshot(aliases)
        added = _append_model_to_alias(aliases, alias_name, model_name)
        normalized = model_aliases.normalize_alias_config(aliases)
        await config.update({"models": {"aliases": normalized}})
        await config.load()
        model_aliases.reset_runtime_state()
        saved_aliases = model_aliases.alias_config_map()

    logger.info(
        "admin model mapping append: mutation_id={} alias={} model={} added={} before={} after={}",
        mutation_id,
        alias_name,
        model_name,
        added,
        before_aliases,
        _alias_pool_snapshot(saved_aliases),
    )
    return {
        "status": "success",
        "added": added,
        "mutation_id": mutation_id,
        "data": {"aliases": saved_aliases},
    }


@router.post("/model-control", tags=[_TAG_ADMIN_SYSTEM])
async def control_model(req: ModelControlRequest):
    """Disable/enable a model or drop it from every virtual-model pool."""
    model_name = req.model.strip()
    action = req.action
    if not model_name:
        raise ValidationError("model must not be empty", param="model")
    if model_registry.get(model_name) is None:
        raise ValidationError(
            f"Unknown model: {model_name}",
            param="model",
            code="unknown_model",
        )

    mutation_id = uuid.uuid4().hex[:12]
    async with _MODEL_MAPPING_MUTATION_LOCK:
        await config.load()
        if action in ("disable", "enable"):
            disabled = list(dict.fromkeys(config.get_list("models.disabled", [])))
            if action == "disable":
                if model_name not in disabled:
                    disabled.append(model_name)
            else:
                disabled = [item for item in disabled if item != model_name]
            await config.update({"models": {"disabled": disabled}})
            await config.load()
            model_aliases.reset_runtime_state()
            logger.info(
                "admin model control: mutation_id={} action={} model={} disabled={}",
                mutation_id,
                action,
                model_name,
                disabled,
            )
            return {
                "status": "success",
                "action": action,
                "model": model_name,
                "disabled": disabled,
                "mutation_id": mutation_id,
            }

        aliases = model_aliases.alias_config_map()
        empty_before = set(_aliases_with_empty_pool(aliases))
        removed = _remove_model_from_aliases(aliases, model_name)
        empty = [
            name
            for name in _aliases_with_empty_pool(aliases)
            if name not in empty_before
        ]
        if empty:
            raise ValidationError(
                f"{', '.join(empty)} would lose every candidate model; disable the model instead",
                param="model",
                code="alias_would_be_empty",
            )
        normalized = model_aliases.normalize_alias_config(aliases)
        for alias_name, alias_cfg in model_aliases.alias_config_map().items():
            normalized.setdefault(alias_name, alias_cfg)
        await config.update({"models": {"aliases": normalized}})
        await config.load()
        model_aliases.reset_runtime_state()
    logger.info(
        "admin model control: mutation_id={} action=remove_mapping model={} aliases={}",
        mutation_id,
        model_name,
        removed,
    )
    return {
        "status": "success",
        "action": action,
        "model": model_name,
        "removed_aliases": removed,
        "mutation_id": mutation_id,
    }
