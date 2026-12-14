"""Chat image embedding helpers (download / local cache / base64 / URL)."""

import asyncio
import base64
from urllib.parse import urlparse

from app.platform.logging.logger import logger
from app.platform.config.snapshot import get_config
from app.platform.errors import UpstreamError, ValidationError
from app.platform.storage import save_local_image


def _to_chat_annotations(anns: list[dict]) -> list[dict]:
    """扁平 annotations → Chat Completions 嵌套格式（内层无 type）"""
    return (
        [
            {
                "type": "url_citation",
                "url_citation": {
                    "url": a["url"],
                    "title": a["title"],
                    "start_index": a["start_index"],
                    "end_index": a["end_index"],
                },
            }
            for a in anns
        ]
        if anns
        else []
    )


async def _download_image_bytes(token: str, url: str) -> tuple[bytes, str]:
    """Download image bytes via the shared asset transport used by /v1/images."""
    from app.dataplane.reverse.protocol.xai_assets import infer_content_type
    from app.dataplane.reverse.transport.assets import download_asset

    try:
        stream, content_type = await download_asset(token, url)
        chunks: list[bytes] = []
        async for chunk in stream:
            chunks.append(chunk)
    except UpstreamError:
        raise
    except Exception as exc:
        raise UpstreamError(f"Image download failed: {exc}") from exc
    return b"".join(chunks), (content_type or infer_content_type(url) or "image/jpeg")


def _save_image(raw: bytes, mime: str, image_id: str) -> str:
    """Save raw bytes to ``${DATA_DIR}/files/images`` and return the file ID."""
    return save_local_image(raw, mime, image_id)


def _is_imagine_public_url(url: str) -> bool:
    try:
        host = urlparse(url or "").hostname or ""
    except Exception:
        return False
    return host.startswith("imagine-public")


async def _resolve_image(token: str, url: str, image_id: str) -> str:
    """Return the image embed text for the response body based on image_format config.

    Format values:
      grok_url  — raw CDN URL (no download)
      local_url — download + serve locally, return accessible URL
      grok_md   — ![image](grok_cdn_url) markdown
      local_md  — ![image](local_url) markdown
      base64    — ![image](data:...) markdown
    """
    cfg = get_config()
    fmt = _normalize_image_format(cfg.get_str("features.image_format", "grok_url"))

    proxy_imagine_public = (
        _is_imagine_public_url(url)
        and cfg.get_bool("features.imagine_public_image_proxy", False)
    )

    # Formats that don't need downloading
    if fmt == "grok_url" and not proxy_imagine_public:
        return url
    if fmt == "grok_md" and not proxy_imagine_public:
        return f"![image]({url})"

    # Formats that require downloading
    try:
        raw, mime = await _download_image_bytes(token, url)
    except Exception as exc:
        logger.warning(
            "chat image download failed: fallback_to=upstream_url error={}", exc
        )
        return url

    if fmt == "base64":
        b64 = base64.b64encode(raw).decode()
        return f"![image](data:{mime};base64,{b64})"

    # local_url / local_md: save to disk and return local path
    file_id = await asyncio.to_thread(_save_image, raw, mime, image_id)
    app_url = cfg.get_str("app.app_url", "").rstrip("/")
    local_url = (
        f"{app_url}/v1/files/image?id={file_id}"
        if app_url
        else f"/v1/files/image?id={file_id}"
    )

    if fmt in {"grok_url", "local_url"}:
        return local_url
    return f"![image]({local_url})"  # grok_md / local_md


def _normalize_image_format(value: str | None) -> str:
    fmt = (value or "grok_url").strip().lower()
    if fmt not in {"grok_url", "local_url", "grok_md", "local_md", "base64"}:
        raise ValidationError(
            "image_format must be one of [grok_url, local_url, grok_md, local_md, base64]",
            param="features.image_format",
        )
    return fmt


__all__ = [
    "_download_image_bytes",
    "_is_imagine_public_url",
    "_normalize_image_format",
    "_resolve_image",
    "_save_image",
    "_to_chat_annotations",
]
