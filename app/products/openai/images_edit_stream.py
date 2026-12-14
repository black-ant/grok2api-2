"""Streaming helpers for /v1/images/edits."""

from dataclasses import dataclass
import re
from typing import Any, AsyncGenerator, Awaitable, Callable
import orjson
from app.platform.logging.logger import logger
from app.platform.errors import UpstreamError, ValidationError
from app.dataplane.reverse.protocol.xai_chat import (
    classify_line,
    raise_for_stream_error,
)
from app.dataplane.reverse.protocol.xai_assets import resolve_asset_reference, resolve_download_url
from app.dataplane.reverse.protocol.xai_image_edit import (
    build_image_edit_payload,
    extract_model_response_file_attachments,
    extract_model_response_urls,
    extract_streaming_response,
)
from app.dataplane.proxy import get_proxy_runtime
from app.dataplane.proxy.adapters.headers import build_http_headers, build_sso_cookie
from app.dataplane.proxy.adapters.session import ResettableSession, build_session_kwargs
from app.dataplane.reverse.runtime.endpoint_table import CHAT

from .images_common import _ImageOutput, _X_USER_ID_RE, _resolve_image_output
from .images_lite import _clamp_progress


_EDIT_MAX_REFERENCES = 7


_EDIT_DEFAULT_SIZE = "1024x1024"


_EDIT_MAX_N = 2


_EDIT_MAX_ATTEMPTS = 2


_EDIT_IMAGE_PLACEHOLDER_RE = re.compile(r"@IMAGE(\d+)\b", re.IGNORECASE)


@dataclass(slots=True)
class _EditReference:
    file_id: str
    content_url: str


def _normalize_edit_inputs(image_inputs: list[str]) -> list[str]:
    """Validate and normalize image-edit reference inputs."""
    cleaned = [item.strip() for item in image_inputs if isinstance(item, str) and item.strip()]
    if not cleaned:
        raise ValidationError("Image edit requires at least one image_url content block", param="messages")
    return cleaned[-_EDIT_MAX_REFERENCES:]


def _normalize_edit_size(size: str) -> str:
    """Validate the only upstream-backed image-edit size."""
    normalized = (size or _EDIT_DEFAULT_SIZE).strip().lower()
    if normalized != _EDIT_DEFAULT_SIZE:
        raise ValidationError(
            f"image edit currently only supports size {_EDIT_DEFAULT_SIZE!r}",
            param="size",
        )
    return _EDIT_DEFAULT_SIZE


def _replace_edit_image_placeholders(
    prompt: str, references: list[_EditReference]
) -> str:
    """Replace @IMAGE1-style placeholders with uploaded asset IDs."""

    def _replace(match: re.Match[str]) -> str:
        image_number = int(match.group(1))
        if image_number < 1 or image_number > len(references):
            return match.group(0)
        return f"@{references[image_number - 1].file_id}"

    return _EDIT_IMAGE_PLACEHOLDER_RE.sub(_replace, prompt)


def _absolutize_asset_url(url: str) -> str:
    """Resolve an assets URL/path to an absolute URL."""
    full_url, _, _ = resolve_download_url(url)
    return full_url


def _extract_user_id(token: str) -> str | None:
    cookie = build_sso_cookie(token)
    match = _X_USER_ID_RE.search(cookie)
    if match:
        return match.group(1)
    return None


def _resolve_edit_final_url(
    *,
    raw_url: str | None,
    asset_id: str | None,
    user_id: str | None,
) -> str | None:
    """Prefer stable asset content URLs over generated image paths for image-edit finals."""
    if asset_id and user_id:
        resolved = resolve_asset_reference(asset_id, "", user_id=user_id)
        if resolved:
            return resolved
    if raw_url:
        return _absolutize_asset_url(raw_url)
    return None


def _collect_edit_results(
    *,
    obj: dict[str, Any],
    final_urls: dict[int, str],
    user_id: str | None,
) -> None:
    """Update final edit image URLs from one parsed SSE payload."""
    stream = extract_streaming_response(obj)
    if stream:
        try:
            progress = int(stream.get("progress") or 0)
        except (TypeError, ValueError):
            progress = 0
        if progress >= 100 and not stream.get("moderated"):
            raw_url = stream.get("imageUrl")
            asset_id = stream.get("assetId")
            resolved_url = _resolve_edit_final_url(
                raw_url=raw_url if isinstance(raw_url, str) and raw_url else None,
                asset_id=asset_id if isinstance(asset_id, str) and asset_id else None,
                user_id=user_id,
            )
            if resolved_url:
                index = _parse_image_index(stream.get("imageIndex"))
                if index is not None:
                    final_urls[index] = resolved_url

    for index, asset_id in enumerate(extract_model_response_file_attachments(obj)):
        resolved_url = _resolve_edit_final_url(raw_url=None, asset_id=asset_id, user_id=user_id)
        if resolved_url:
            final_urls.setdefault(index, resolved_url)

    for index, url in enumerate(extract_model_response_urls(obj)):
        final_urls.setdefault(index, _absolutize_asset_url(url))


def _parse_image_index(value: Any) -> int | None:
    """Return a non-negative image index from upstream metadata."""
    try:
        index = int(value)
    except (TypeError, ValueError):
        return None
    return index if index >= 0 else None


async def _collect_edit_final_urls(
    *,
    token: str,
    prompt: str,
    image_references: list[str],
    parent_post_id: str,
    timeout_s: float,
    progress_cb: Callable[[int, int], Awaitable[None]] | None = None,
) -> dict[int, str]:
    """Collect final image URLs from the dedicated image-edit SSE stream."""
    final_urls: dict[int, str] = {}
    user_id = _extract_user_id(token)
    async for line in _stream_image_edit(
        token,
        prompt,
        image_references,
        parent_post_id,
        timeout_s=timeout_s,
    ):
        ev_type, data = classify_line(line)
        if ev_type == "done":
            break
        if ev_type != "data" or not data:
            continue
        try:
            obj = orjson.loads(data)
        except Exception:
            continue
        raise_for_stream_error(obj)
        stream = extract_streaming_response(obj)
        if stream and progress_cb is not None:
            index = _parse_image_index(stream.get("imageIndex"))
            if index is not None:
                try:
                    progress = _clamp_progress(int(stream.get("progress") or 0))
                except (TypeError, ValueError):
                    progress = 0
                await progress_cb(index, progress)
        _collect_edit_results(obj=obj, final_urls=final_urls, user_id=user_id)

    if not final_urls:
        raise UpstreamError("Image edit returned no images")
    return final_urls


async def _collect_edit_images(
    *,
    token: str,
    prompt: str,
    image_references: list[str],
    parent_post_id: str,
    requested_n: int,
    response_format: str,
    timeout_s: float,
    progress_cb: Callable[[int, int], Awaitable[None]] | None = None,
) -> list[_ImageOutput]:
    """Collect up to *requested_n* edit results.

    Upstream image-edit requests are issued with a fixed batch size of 2.
    If one batch returns fewer usable finals than requested, issue one more
    attempt and merge unique results.
    """
    images: list[_ImageOutput] = []
    seen_urls: set[str] = set()

    for _ in range(_EDIT_MAX_ATTEMPTS):
        final_urls = await _collect_edit_final_urls(
            token=token,
            prompt=prompt,
            image_references=image_references,
            parent_post_id=parent_post_id,
            timeout_s=timeout_s,
            progress_cb=progress_cb,
        )
        for _, url in sorted(final_urls.items()):
            if url in seen_urls:
                continue
            seen_urls.add(url)
            images.append(
                await _resolve_image_output(
                    token=token,
                    url=url,
                    response_format=response_format,
                )
            )
            if len(images) >= requested_n:
                return images[:requested_n]

        if len(images) >= requested_n:
            break

    if len(images) < requested_n:
        logger.warning(
            "image edit returned fewer images than requested: requested={} received={}",
            requested_n, len(images),
        )
    return images[:requested_n]


async def _stream_image_edit(
    token: str,
    prompt: str,
    image_references: list[str],
    parent_post_id: str,
    *,
    timeout_s: float = 120.0,
) -> AsyncGenerator[str, None]:
    proxy = await get_proxy_runtime()
    lease = await proxy.acquire()
    payload = build_image_edit_payload(
        prompt=prompt,
        image_references=image_references,
        parent_post_id=parent_post_id,
    )
    headers = build_http_headers(
        token,
        lease=lease,
        origin="https://grok.com",
        referer=f"https://grok.com/imagine/post/{parent_post_id}",
    )
    kwargs = build_session_kwargs(lease=lease)

    async with ResettableSession(**kwargs) as session:
        response = await session.post(
            CHAT,
            headers=headers,
            data=orjson.dumps(payload),
            timeout=timeout_s,
            stream=True,
        )
        if response.status_code != 200:
            body = response.content.decode("utf-8", "replace")[:300]
            raise UpstreamError(
                f"Image-edit upstream returned {response.status_code}",
                status=response.status_code,
                body=body,
            )
        async for line in response.aiter_lines():
            yield line
