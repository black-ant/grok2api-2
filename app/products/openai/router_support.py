"""Shared resolution, availability and Codex-catalog helpers for /v1 routes."""

import base64
import binascii
import mimetypes

from fastapi import Request, UploadFile
from app.platform.config.snapshot import get_config
from app.control.account.state_machine import is_manageable
from app.platform.errors import ValidationError
from app.platform.logging.logger import logger
from app.control.model import aliases as model_aliases
from app.control.model.cooldown import blocked_models
from app.control.model.spec import ModelSpec
from app.control.account.quota_defaults import supports_mode

_POOL_ID_TO_NAME = {0: "basic", 1: "super", 2: "heavy"}

_TAG_MODELS = "OpenAI - Models"

_TAG_CHAT = "OpenAI - Chat"

_TAG_RESPONSES = "OpenAI - Responses"

_TAG_IMAGES = "OpenAI - Images"

_TAG_VIDEOS = "OpenAI - Videos"

_TAG_AUDIO = "OpenAI - Audio"

_TAG_FILES = "OpenAI - Files"

_CODEX_MODEL_METADATA: dict[str, dict[str, object]] = {
    "grok-4.3": {
        "context_window": 1_000_000,
        "description": "xAI Grok 4.3 high-capacity reasoning model.",
    },
    "grok-4.5": {
        "context_window": 500_000,
        "description": "xAI Grok 4.5 frontier model with reasoning and vision.",
    },
    "grok-4.6": {
        "context_window": 500_000,
        "description": "xAI Grok 4.6 frontier model with reasoning and vision.",
    },
    "grok-4.7": {
        "context_window": 500_000,
        "description": "xAI Grok 4.7 frontier model with reasoning and vision.",
    },
    "grok-4.20-0309": {
        "context_window": 2_000_000,
        "description": "xAI Grok 4.20 reasoning model.",
    },
    "grok-4.20-0309-reasoning": {
        "context_window": 2_000_000,
        "description": "xAI Grok 4.20 reasoning model.",
    },
    "grok-4.20-0309-non-reasoning": {
        "context_window": 2_000_000,
        "description": "xAI Grok 4.20 non-reasoning model.",
    },
    "grok-4.20-multi-agent-0309": {
        "context_window": 2_000_000,
        "description": "xAI Grok 4.20 multi-agent model.",
    },
    "grok-build-0.1": {
        "context_window": 256_000,
        "description": "xAI Grok Build 0.1 coding model.",
    },
    "grok-build-console": {
        "context_window": 256_000,
        "description": "xAI Grok Build 0.1 coding model.",
    },
}

_CODEX_REASONING_LEVELS: dict[str, tuple[str, ...]] = {
    "grok-4.3": ("none", "low", "medium", "high"),
    "grok-4.3-console": ("none", "low", "medium", "high"),
    "grok-4.5": ("low", "medium", "high"),
    "grok-4.5-console": ("low", "medium", "high"),
    "grok-4.6": ("low", "medium", "high", "xhigh"),
    "grok-4.7": ("low", "medium", "high", "xhigh"),
    "grok-4.20-0309-non-reasoning-console": ("none",),
    "grok-4.20-multi-agent-console": ("low", "medium", "high", "xhigh"),
    "grok-build-0.1": ("none",),
    "grok-build-console": ("none",),
    "grok-composer-2.5-fast": ("none",),
}

_CODEX_FIXED_REASONING_MODELS = frozenset({
    "grok-4.20-0309-reasoning-console",
})

async def _available_pools(request: Request) -> frozenset[str]:
    repo = getattr(request.app.state, "repository", None)
    if repo is None:
        return frozenset()

    snapshot = await repo.runtime_snapshot()
    pools = {record.pool for record in snapshot.items if is_manageable(record)}
    return frozenset(pools)

def _model_available_for_pools(spec: ModelSpec, pools: frozenset[str]) -> bool:
    if not spec.enabled:
        return False
    for pool_id in spec.pool_candidates():
        pool = _POOL_ID_TO_NAME[pool_id]
        if pool in pools and supports_mode(pool, int(spec.mode_id)):
            return True
    return False

async def _resolve_model_for_request(
    model_name: str,
    request: Request | None = None,
    *,
    require_api: bool = True,
):
    pools = await _available_pools(request) if request is not None else None
    resolved = model_aliases.resolve(
        model_name,
        available_pools=pools,
        is_available=_model_available_for_pools,
        blocked_model_names=blocked_models(),
    )
    if resolved is None:
        return None
    if resolved.is_virtual and not model_aliases.is_resolution_usable(resolved):
        logger.error(
            "virtual model resolved to incompatible candidate: alias={} candidate={}",
            model_name,
            resolved.model,
        )
        return None
    if (
        pools is not None
        and not resolved.is_virtual
        and not _model_available_for_pools(resolved.spec, pools)
    ):
        return None
    if require_api and not resolved.spec.supported_in_api:
        return None
    return resolved

def _set_request_log_state(request: Request, **values: object) -> None:
    state = getattr(request, "state", None)
    if state is None:
        return
    for key, value in values.items():
        setattr(state, key, value)

def _message_image_count(messages: list[dict]) -> int:
    return sum(
        1
        for message in messages
        for item in (message.get("content") if isinstance(message.get("content"), list) else [])
        if isinstance(item, dict) and item.get("type") in {"image_url", "input_image"}
    )

def _image_operation(spec, reference_count: int) -> str:
    """Pick the image pipeline for one chat request.

    Plain prompts keep generating images; a prompt that carries reference
    images is routed to the edit pipeline so clients can stay on one model
    name. A model without edit support reports the mismatch instead of
    silently dropping the uploaded images.
    """
    if reference_count == 0:
        return "image" if spec.is_image() else "image_edit"
    if spec.is_image_edit():
        return "image_edit"
    raise ValidationError(
        f"Model {spec.model_name!r} does not support image editing with "
        "reference images; use an edit-capable image model",
        param="messages",
    )

def _standard_model_entry(
    *,
    model_id: str,
    public_name: str,
    created: int,
    supported_in_api: bool = True,
    availability_note: str | None = None,
    virtual: bool = False,
    resolved_model: str | None = None,
) -> dict[str, object]:
    entry: dict[str, object] = {
        "id": model_id,
        "object": "model",
        "created": created,
        "owned_by": "xai",
        "name": public_name,
        "supported_in_api": bool(supported_in_api),
    }
    if not supported_in_api:
        if availability_note:
            entry["availability_note"] = availability_note
    if virtual:
        entry["virtual"] = True
        if resolved_model:
            entry["resolved_model"] = resolved_model
    return entry

def _codex_reasoning_levels(model_id: str, spec: ModelSpec) -> list[str]:
    if not (spec.is_chat() or spec.is_console_chat()):
        return []
    for suffix in ("xhigh", "high", "medium", "low"):
        if model_id.endswith(f"-{suffix}"):
            return [suffix]
    explicit_levels = _CODEX_REASONING_LEVELS.get(model_id)
    if explicit_levels is not None:
        return list(explicit_levels)
    if model_id in _CODEX_FIXED_REASONING_MODELS:
        return []
    if "reasoning" in model_id or model_id.endswith(("-expert", "-heavy")):
        return ["high"]
    if int(spec.mode_id) == 1:
        return ["none"]
    return ["none", "low", "medium", "high"]

def _codex_model_catalog(
    entries: list[tuple[str, ModelSpec, str]],
) -> dict[str, list[dict[str, object]]]:
    descriptions = {
        "none": "No reasoning",
        "minimal": "Minimal reasoning for the fastest responses",
        "low": "Fast responses with lighter reasoning",
        "medium": "Balances speed and reasoning depth for everyday tasks",
        "high": "Greater reasoning depth for complex problems",
        "xhigh": "Extra high reasoning depth for complex problems",
        "max": "Maximum reasoning depth for the hardest problems",
    }
    models: list[dict[str, object]] = []
    for index, (model_id, spec, public_name) in enumerate(entries, start=1):
        metadata = _CODEX_MODEL_METADATA.get(model_id, {})
        context_window = int(metadata.get("context_window", 128_000))
        levels = _codex_reasoning_levels(model_id, spec)
        reasoning_supported = model_id in _CODEX_FIXED_REASONING_MODELS or any(
            level != "none" for level in levels
        )
        default_level = levels[0] if levels else "none"
        if levels == ["high"]:
            default_level = "high"
        if levels == ["xhigh"]:
            default_level = "xhigh"
        reasoning_levels = [
            {"effort": level, "description": descriptions[level]}
            for level in levels
        ]
        is_media = spec.is_image() or spec.is_image_edit() or spec.is_video()
        model_entry: dict[str, object] = {
            "slug": model_id,
            "display_name": public_name,
            "description": str(metadata.get("description", public_name)),
            "default_reasoning_level": default_level,
            "supported_reasoning_levels": reasoning_levels,
            "shell_type": "shell_command",
            "visibility": "hide" if is_media else "list",
            "minimal_client_version": "0.0.0",
            "supported_in_api": True,
            "priority": index,
            "additional_speed_tiers": [],
            "service_tiers": [],
            "default_service_tier": None,
            "availability_nux": None,
            "upgrade": None,
            "base_instructions": "",
            "model_messages": None,
            "include_skills_usage_instructions": False,
            "supports_reasoning_summary_parameter": reasoning_supported,
            "supports_reasoning_summaries": reasoning_supported,
            "default_reasoning_summary": "auto",
            "support_verbosity": False,
            "default_verbosity": None,
            "apply_patch_tool_type": None,
            "web_search_tool_type": "",
            "truncation_policy": {"mode": "tokens", "limit": 10000},
            "supports_parallel_tool_calls": bool(
                spec.is_chat() or spec.is_console_chat()
            ),
            "supports_image_detail_original": False,
            "context_window": context_window,
            "max_context_window": context_window,
            "auto_compact_token_limit": None,
            "effective_context_window_percent": 95,
            "experimental_supported_tools": [],
            "input_modalities": ["text", "image"]
            if (spec.is_chat() or spec.is_console_chat())
            else ["text"],
            "supports_search_tool": False,
            "use_responses_lite": False,
        }
        model_entry["supported_in_api"] = bool(spec.supported_in_api)
        if not spec.supported_in_api and spec.availability_note:
            model_entry["availability_note"] = spec.availability_note
        models.append(model_entry)
    return {"models": models}

_SSE_HEADERS = {"Cache-Control": "no-cache", "Connection": "keep-alive"}

_VALID_ROLES = {"developer", "system", "user", "assistant", "tool"}

_USER_BLOCK_TYPES = {"text", "image_url", "input_audio", "file"}

_ALLOWED_SIZES = {"1280x720", "720x1280", "1792x1024", "1024x1792", "1024x1024"}

_ASPECT_RATIO_TO_SIZE = {
    "16:9": "1280x720",
    "9:16": "720x1280",
    "3:2": "1792x1024",
    "2:3": "1024x1792",
    "1:1": "1024x1024",
}

_VIDEO_ASPECT_RATIO_TO_SIZE = {
    "16:9": "1280x720",
    "9:16": "720x1280",
    "1:1": "1024x1024",
}

_EFFORT_VALUES = {"none", "minimal", "low", "medium", "high", "xhigh", "max"}

_LITE_IMAGE_MODELS = {"grok-imagine-image-lite"}

def _validate_image_n(model_name: str, n: int, *, param: str) -> None:
    max_n = 4 if model_name in _LITE_IMAGE_MODELS else 10
    if not (1 <= n <= max_n):
        raise ValidationError(
            f"n must be between 1 and {max_n} for model {model_name!r}",
            param=param,
        )

def _validate_image_edit_n(n: int, *, param: str, model: str | None = None) -> None:
    maximum = 10 if model in {
        "grok-imagine-image-quality",
        "grok-imagine-image-2.0",
        "grok-imagine-image-quality-2.0",
    } else 2
    if not (1 <= n <= maximum):
        raise ValidationError(
            f"n must be between 1 and {maximum} for image edit",
            param=param,
        )

async def _upload_to_data_uri(upload: UploadFile, *, param: str) -> str:
    max_bytes = max(1, get_config().get_int("asset.input_max_mb", 20)) * 1024 * 1024
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk_size = min(1024 * 1024, max_bytes - total + 1)
        chunk = await upload.read(chunk_size)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ValidationError(
                f"Uploaded file exceeds the {max_bytes // (1024 * 1024)} MB limit",
                param=param,
            )
        chunks.append(chunk)
    raw = b"".join(chunks)
    if not raw:
        raise ValidationError("Uploaded image cannot be empty", param=param)

    mime = (
        (upload.content_type or "").strip().lower()
        or mimetypes.guess_type(upload.filename or "")[0]
        or "application/octet-stream"
    )
    if not mime.startswith("image/"):
        raise ValidationError("Uploaded file must be an image", param=param)

    try:
        blob_b64 = base64.b64encode(raw).decode("ascii")
    except (ValueError, TypeError, binascii.Error) as exc:
        raise ValidationError("Failed to encode uploaded image", param=param) from exc
    return f"data:{mime};base64,{blob_b64}"
