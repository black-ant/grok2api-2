"""Image output normalisation / local caching shared by the image paths."""

from dataclasses import dataclass
import asyncio
import base64
import binascii
import hashlib
import re
from typing import Any, AsyncGenerator, Awaitable, Callable
from urllib.parse import urlparse
import orjson
from app.platform.config.snapshot import get_config
from app.platform.errors import RateLimitError, UpstreamError, ValidationError
from app.platform.runtime.clock import now_s
from app.platform.storage import save_local_image
from app.control.model.enums import ModeId
from app.control.model.spec import ModelSpec
from app.control.account.enums import FeedbackKind
from app.dataplane.reverse.protocol.xai_assets import infer_content_type
from app.dataplane.reverse.transport.assets import download_asset
from ._format import (
    make_stream_chunk,
)
from app.products._chat_shared import (
    _fail_sync,
    _feedback_kind,
    _quota_sync,
)


_X_USER_ID_RE = re.compile(r"(?:^|;\s*)x-userid=([^;]+)")


_RATIO_MAP: dict[str, str] = {
    "1280x720":  "16:9", "16:9": "16:9",
    "720x1280":  "9:16", "9:16": "9:16",
    "1792x1024": "3:2",  "3:2":  "3:2",
    "1024x1792": "2:3",  "2:3":  "2:3",
    "1024x1024": "1:1",  "1:1":  "1:1",
}


def resolve_aspect_ratio(size: str) -> str:
    return _RATIO_MAP.get(size, "2:3")


@dataclass(slots=True)
class _ImageOutput:
    api_value:      str
    markdown_value: str


def _normalize_response_format(response_format: str) -> str:
    fmt = (response_format or "url").strip().lower()
    if fmt not in {"url", "b64_json"}:
        raise ValidationError(
            "response_format must be one of ['url', 'b64_json']",
            param="response_format",
        )
    return fmt


def _app_url() -> str:
    return get_config().get_str("app.app_url", "").rstrip("/")


def _local_image_url(file_id: str) -> str:
    app_url = _app_url()
    return f"{app_url}/v1/files/image?id={file_id}"


def _extract_image_file_id(url: str) -> str:
    parts = [part for part in url.split("/") if part]
    for part in reversed(parts):
        stem = part.split(".", 1)[0]
        if stem and stem not in {"image", "original", "thumbnail"}:
            return stem
    return hashlib.sha1(url.encode("utf-8")).hexdigest()[:32]


def _is_imagine_public_url(url: str) -> bool:
    try:
        host = urlparse(url or "").hostname or ""
    except Exception:
        return False
    return host.startswith("imagine-public")


def _save_image(raw: bytes, mime: str, file_id: str) -> str:
    return save_local_image(raw, mime, file_id)


async def _download_image_bytes(token: str, url: str) -> tuple[bytes, str]:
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


async def _resolve_image_output(
    *,
    token: str,
    url: str,
    response_format: str,
    blob_b64: str | None = None,
) -> _ImageOutput:
    fmt = _normalize_response_format(response_format)
    cfg = get_config()
    if (
        fmt == "url"
        and _is_imagine_public_url(url)
        and not cfg.get_bool("features.imagine_public_image_proxy", False)
    ):
        return _ImageOutput(api_value=url, markdown_value=f"![image]({url})")
    if fmt == "url" and not _app_url():
        return _ImageOutput(api_value=url, markdown_value=f"![image]({url})")

    mime = infer_content_type(url) or "image/jpeg"
    if blob_b64 is not None:
        try:
            raw = base64.b64decode(blob_b64)
        except (ValueError, TypeError, binascii.Error) as exc:
            raise UpstreamError(f"Invalid upstream image blob: {exc}") from exc
    else:
        raw, mime = await _download_image_bytes(token, url)

    if fmt == "b64_json":
        b64 = blob_b64 or base64.b64encode(raw).decode()
        data_uri = f"data:{mime};base64,{b64}"
        return _ImageOutput(api_value=b64, markdown_value=f"![image]({data_uri})")

    file_id = await asyncio.to_thread(
        _save_image,
        raw,
        mime,
        _extract_image_file_id(url),
    )
    local_url = _local_image_url(file_id)
    return _ImageOutput(api_value=local_url, markdown_value=f"![image]({local_url})")


def _output_content(image: _ImageOutput, *, chat_format: bool) -> str:
    return image.markdown_value if chat_format else image.api_value


_LITE_IMAGE_MODELS = frozenset({"grok-imagine-image-lite"})


_PRO_IMAGE_MODELS  = frozenset({"grok-imagine-image-pro"})


def _is_console_image_model(spec: ModelSpec) -> bool:
    return spec.mode_id == ModeId.CONSOLE and spec.is_image()


def _console_image_content(item: dict[str, Any]) -> str:
    url = str(item.get("url") or "").strip()
    if url:
        return url
    encoded = str(item.get("b64_json") or "").strip()
    if encoded:
        return f"data:image/png;base64,{encoded}"
    return ""


async def _run_console_image_request(
    *,
    spec: ModelSpec,
    runner: Callable[[str], Awaitable[dict[str, Any]]],
) -> dict[str, Any]:
    from app.dataplane.account import _directory as _acct_dir

    if _acct_dir is None:
        raise RateLimitError("Account directory not initialised")
    acct = await _acct_dir.reserve(
        pool_candidates=spec.pool_candidates(),
        mode_id=int(spec.mode_id),
        now_s_override=now_s(),
    )
    if acct is None:
        raise RateLimitError("No available accounts for Console image generation")
    token = acct.token
    success = False
    fail_exc: BaseException | None = None
    try:
        result = await runner(token)
        success = True
        return result
    except BaseException as exc:
        fail_exc = exc
        raise
    finally:
        await _acct_dir.release(acct)
        kind = (
            FeedbackKind.SUCCESS
            if success
            else _feedback_kind(fail_exc)
            if fail_exc
            else FeedbackKind.SERVER_ERROR
        )
        await _acct_dir.feedback(token, kind, acct.mode_id)
        if success:
            asyncio.create_task(_quota_sync(token, acct.mode_id))
        else:
            asyncio.create_task(_fail_sync(token, acct.mode_id, fail_exc))


def _console_image_stream(
    *,
    model: str,
    result: dict[str, Any],
    response_id: str,
) -> AsyncGenerator[str, None]:
    async def _stream() -> AsyncGenerator[str, None]:
        for item in result.get("data", []):
            if not isinstance(item, dict):
                continue
            content = _console_image_content(item)
            if content:
                chunk = make_stream_chunk(response_id, model, content)
                yield f"data: {orjson.dumps(chunk).decode()}\n\n"
        final = make_stream_chunk(response_id, model, "", is_final=True)
        yield f"data: {orjson.dumps(final).decode()}\n\n"
        yield "data: [DONE]\n\n"

    return _stream()
