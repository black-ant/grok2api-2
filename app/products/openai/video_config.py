"""Video request normalisation, payload builders and output rendering."""

from dataclasses import dataclass
import asyncio
import hashlib
import html
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
import orjson
from app.platform.config.snapshot import get_config
from app.platform.errors import (
    AppError,
    UpstreamError,
    ValidationError,
)
from app.platform.logging.logger import logger
from app.platform.storage import save_local_video
from app.dataplane.reverse.protocol.xai_assets import (
    resolve_download_url,
)
from app.dataplane.reverse.transport.assets import download_asset


_IMAGE_MEDIA_TYPE = "MEDIA_POST_TYPE_IMAGE"


_VIDEO_MEDIA_TYPE = "MEDIA_POST_TYPE_VIDEO"


_VIDEO_MODEL_NAME = "imagine-video-gen"


_VIDEO_QUALITY = "standard"


_VIDEO_OBJECT = "video"


_VIDEO_JOB_TTL_S = 3600


_VIDEO_EXTENSION_REF_TYPE = "ORIGINAL_REF_TYPE_VIDEO_EXTENSION"


_VIDEO_IDEMPOTENCY_MAX_LENGTH = 128


_VIDEO_RETRYABLE_STATUSES = frozenset({401, 403, 408, 425, 429, 500, 502, 503, 504})


_TRUSTED_VIDEO_HOST_SUFFIXES = (".grok.com", ".vidgen.x.ai")


_SUPPORTED_VIDEO_LENGTHS = frozenset({6, 10, 12, 16, 20})


_VIDEO_SIZE_MAP: dict[str, tuple[str, str]] = {
    "720x1280": ("9:16", "720p"),
    "1280x720": ("16:9", "720p"),
    "1024x1024": ("1:1", "720p"),
    "1024x1792": ("9:16", "720p"),
    "1792x1024": ("16:9", "720p"),
}


_PRESET_FLAGS = {
    "fun": "--mode=extremely-crazy",
    "normal": "--mode=normal",
    "spicy": "--mode=extremely-spicy-or-crazy",
    "custom": "--mode=custom",
}


@dataclass(slots=True)
class _VideoArtifact:
    video_url: str
    video_post_id: str
    asset_id: str
    thumbnail_url: str
    remixed_from_video_id: str | None = None


@dataclass(slots=True)
class _VideoReference:
    content_url: str
    post_id: str


def _normalize_idempotency_key(value: str | None) -> str | None:
    normalized = (value or "").strip()
    if not normalized:
        return None
    if len(normalized) > _VIDEO_IDEMPOTENCY_MAX_LENGTH:
        raise ValidationError(
            f"Idempotency-Key must be at most {_VIDEO_IDEMPOTENCY_MAX_LENGTH} characters",
            param="Idempotency-Key",
        )
    return normalized


def _video_request_signature(
    *,
    model: str,
    prompt: str,
    seconds: int,
    size: str,
    resolution_name: str | None,
    preset: str | None,
    input_references: list[dict[str, Any]] | None,
) -> str:
    payload = {
        "model": model,
        "prompt": prompt,
        "seconds": seconds,
        "size": size,
        "resolution_name": resolution_name,
        "preset": preset,
        "input_references": input_references or [],
    }
    return hashlib.sha256(
        orjson.dumps(payload, option=orjson.OPT_SORT_KEYS)
    ).hexdigest()


def _is_safe_video_url(value: str) -> bool:
    try:
        parsed = urlparse(value)
        host = (parsed.hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return (
        parsed.scheme.lower() == "https"
        and bool(host)
        and not parsed.username
        and not parsed.password
        and (host == "grok.com" or any(host.endswith(suffix) for suffix in _TRUSTED_VIDEO_HOST_SUFFIXES))
    )


def _video_content_type(raw: bytes, content_type: str | None) -> str:
    normalized = (content_type or "").split(";", 1)[0].strip().lower()
    if normalized.startswith("video/"):
        return normalized
    if raw[:1] in {b"<", b"{"}:
        return normalized
    if len(raw) >= 8 and raw[4:8] == b"ftyp":
        return "video/mp4"
    if raw.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm"
    return "video/mp4"


def _safe_video_filename(file_id: str, content_type: str) -> str:
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "", str(file_id or "")).strip("._-") or "video"
    media_type = (content_type or "video/mp4").split(";", 1)[0].strip().lower()
    extension = {
        "video/mp4": ".mp4",
        "video/webm": ".webm",
        "video/quicktime": ".mov",
        "video/x-m4v": ".m4v",
        "video/x-msvideo": ".avi",
        "video/x-matroska": ".mkv",
    }.get(media_type, ".mp4")
    return f"{safe_id}{extension}"


def _is_video_retryable(exc: BaseException) -> bool:
    return isinstance(exc, UpstreamError) and exc.status in _VIDEO_RETRYABLE_STATUSES


def _video_attempt_limit() -> int:
    configured = get_config().get_int("video.max_attempts", 3)
    return max(1, min(10, configured))


def _build_message(prompt: str, preset: str) -> str:
    return f"{prompt} {_PRESET_FLAGS.get(preset, '--mode=custom')}".strip()


def _progress_reason(progress: int) -> str:
    return f"视频正在生成 {max(0, min(100, int(progress)))}%"


def _progress_reason_delta(progress: int) -> str:
    return _progress_reason(progress) + "\n"


def _coerce_seconds(value: str | int | None) -> int:
    if value is None:
        return 6
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if not text:
        return 6
    try:
        return int(text)
    except ValueError as exc:
        raise ValidationError(
            "seconds must be an integer string", param="seconds"
        ) from exc


def validate_video_length(seconds: int) -> None:
    if seconds not in _SUPPORTED_VIDEO_LENGTHS:
        allowed = ", ".join(str(item) for item in sorted(_SUPPORTED_VIDEO_LENGTHS))
        raise ValidationError(f"seconds must be one of [{allowed}]", param="seconds")


def _resolve_video_size(size: str) -> tuple[str, str]:
    normalized = (size or "720x1280").strip()
    config = _VIDEO_SIZE_MAP.get(normalized)
    if config is None:
        allowed = ", ".join(_VIDEO_SIZE_MAP)
        raise ValidationError(f"size must be one of [{allowed}]", param="size")
    return config


def _resolve_video_resolution_name(value: str | None, *, default: str = "720p") -> str:
    normalized = (value or default).strip().lower()
    if normalized not in {"480p", "720p"}:
        raise ValidationError(
            "resolution_name must be one of [480p, 720p]", param="resolution_name"
        )
    return normalized


def _resolve_video_preset(value: str | None, *, default: str = "custom") -> str:
    normalized = (value or default).strip().lower()
    if normalized not in _PRESET_FLAGS:
        allowed = ", ".join(sorted(_PRESET_FLAGS))
        raise ValidationError(f"preset must be one of [{allowed}]", param="preset")
    return normalized


def _build_segment_lengths(seconds: int) -> list[int]:
    if seconds == 6:
        return [6]
    if seconds == 10:
        return [10]
    if seconds == 12:
        return [6, 6]
    if seconds == 16:
        return [10, 6]
    if seconds == 20:
        return [10, 10]
    validate_video_length(seconds)
    raise AssertionError("unreachable")


def _video_create_payload(
    *,
    prompt: str,
    parent_post_id: str,
    aspect_ratio: str,
    resolution_name: str,
    video_length: int,
    preset: str,
    image_references: list[str] | None = None,
) -> dict[str, Any]:
    video_gen_config: dict[str, Any] = {
        "parentPostId": parent_post_id,
        "aspectRatio": aspect_ratio,
        "videoLength": video_length,
        "resolutionName": resolution_name,
    }
    if image_references:
        video_gen_config["isVideoEdit"] = False
        video_gen_config["isReferenceToVideo"] = True
        video_gen_config["imageReferences"] = image_references
    return {
        "temporary": True,
        "modelName": _VIDEO_MODEL_NAME,
        "message": _build_message(prompt, preset),
        "enableSideBySide": True,
        "responseMetadata": {
            "experiments": [],
            "modelConfigOverride": {
                "modelMap": {
                    "videoGenModelConfig": video_gen_config,
                }
            },
        },
    }


def _video_extend_start_time(seconds: int) -> float:
    return round(seconds + (1.0 / 24.0), 6)


def _video_extend_payload(
    *,
    prompt: str,
    parent_post_id: str,
    extend_post_id: str,
    aspect_ratio: str,
    resolution_name: str,
    video_length: int,
    preset: str,
    start_time_s: float,
) -> dict[str, Any]:
    return {
        "temporary": True,
        "modelName": _VIDEO_MODEL_NAME,
        "message": _build_message(prompt, preset),
        "enableSideBySide": True,
        "responseMetadata": {
            "experiments": [],
            "modelConfigOverride": {
                "modelMap": {
                    "videoGenModelConfig": {
                        "isVideoExtension": True,
                        "videoExtensionStartTime": start_time_s,
                        "extendPostId": extend_post_id,
                        "stitchWithExtendPostId": True,
                        "originalPrompt": prompt,
                        "originalPostId": parent_post_id,
                        "originalRefType": _VIDEO_EXTENSION_REF_TYPE,
                        "mode": preset,
                        "aspectRatio": aspect_ratio,
                        "videoLength": video_length,
                        "resolutionName": resolution_name,
                        "parentPostId": parent_post_id,
                        "isVideoEdit": False,
                    }
                }
            },
        },
    }


def _extract_streaming_video_response(data: dict[str, Any]) -> dict[str, Any] | None:
    result = data.get("result")
    if not isinstance(result, dict):
        return None
    response = result.get("response")
    if not isinstance(response, dict):
        return None
    stream = response.get("streamingVideoGenerationResponse")
    return stream if isinstance(stream, dict) else None


def _extract_model_response_file_attachments(data: dict[str, Any]) -> list[str]:
    result = data.get("result")
    if not isinstance(result, dict):
        return []
    response = result.get("response")
    if not isinstance(response, dict):
        return []
    model_response = response.get("modelResponse")
    if not isinstance(model_response, dict):
        return []
    attachments = model_response.get("fileAttachments")
    if not isinstance(attachments, list):
        return []
    return [item for item in attachments if isinstance(item, str) and item]


def _absolutize_video_url(url: str) -> str:
    full_url, _, _ = resolve_download_url(url)
    return full_url if _is_safe_video_url(full_url) else ""


def _is_upstream_asset_content_url(value: str) -> bool:
    parsed = urlparse(value)
    return (
        parsed.scheme == "https"
        and parsed.netloc == "assets.grok.com"
        and parsed.path.endswith("/content")
    )


def _exception_message(exc: BaseException) -> str:
    if isinstance(exc, BaseExceptionGroup):
        messages = [
            _exception_message(child)
            for child in exc.exceptions
            if not isinstance(child, asyncio.CancelledError)
        ]
        return "; ".join(message for message in messages if message) or str(exc)
    if isinstance(exc, AppError):
        return exc.message
    return str(exc)


async def _download_video_bytes(token: str, url: str) -> tuple[bytes, str]:
    if not _is_safe_video_url(url):
        raise UpstreamError("Video output URL is not a trusted Grok asset URL", status=502)
    try:
        stream, content_type = await download_asset(token, url, url_validator=_is_safe_video_url)
        chunks: list[bytes] = []
        async for chunk in stream:
            chunks.append(chunk)
    except UpstreamError:
        raise
    except Exception as exc:
        raise UpstreamError(f"Video download failed: {exc}") from exc
    raw = b"".join(chunks)
    if not raw:
        raise UpstreamError("Video download returned empty content", status=502)
    if raw.lstrip()[:1] in {b"<", b"{"}:
        raise UpstreamError("Video download returned non-video content", status=502)
    normalized_type = _video_content_type(raw, content_type)
    if content_type and not normalized_type.startswith("video/"):
        raise UpstreamError("Video download returned non-video content", status=502)
    return raw, normalized_type


def _save_video_bytes(raw: bytes, file_id: str, mime: str = "video/mp4") -> Path:
    return save_local_video(raw, file_id, mime)


def _local_video_url(file_id: str) -> str:
    app_url = get_config().get_str("app.app_url", "").rstrip("/")
    return (
        f"{app_url}/v1/files/video?id={file_id}"
        if app_url
        else f"/v1/files/video?id={file_id}"
    )


def _normalize_video_format(value: str | None) -> str:
    fmt = (value or "grok_url").strip().lower()
    if fmt not in {"grok_url", "local_url", "grok_html", "local_html"}:
        raise ValidationError(
            "video_format must be one of [grok_url, local_url, grok_html, local_html]",
            param="features.video_format",
        )
    return fmt


def _render_video_html(url: str) -> str:
    safe_url = html.escape(url, quote=True)
    return f'<video controls src="{safe_url}"></video>'


async def _resolve_video_output(*, token: str, url: str, file_id: str) -> str:
    if not _is_safe_video_url(url):
        raise UpstreamError("Video output URL is not a trusted Grok asset URL", status=502)
    fmt = _normalize_video_format(
        get_config().get_str("features.video_format", "grok_url")
    )
    if fmt == "grok_url":
        return url
    if fmt == "grok_html":
        return _render_video_html(url)

    try:
        raw, mime = await _download_video_bytes(token, url)
        await asyncio.to_thread(_save_video_bytes, raw, file_id, mime)
    except Exception as exc:
        logger.debug("video download fallback_to=upstream_url error={}", exc)
        return url if fmt == "local_url" else _render_video_html(url)

    local_url = _local_video_url(file_id)
    return local_url if fmt == "local_url" else _render_video_html(local_url)
