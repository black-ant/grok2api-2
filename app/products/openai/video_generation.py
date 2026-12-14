"""Upstream video capture / generation pipelines."""

import asyncio
from typing import Any, AsyncGenerator, Awaitable, Callable
import orjson
from app.platform.config.snapshot import get_config
from app.platform.errors import (
    RateLimitError,
    UpstreamError,
    ValidationError,
)
from app.platform.runtime.clock import now_s
from app.control.account.enums import FeedbackKind
from app.control.model import aliases as model_aliases
from app.dataplane.proxy import get_proxy_runtime
from app.dataplane.proxy.adapters.headers import build_http_headers
from app.dataplane.proxy.adapters.session import ResettableSession, build_session_kwargs
from app.dataplane.reverse.protocol.xai_assets import (
    resolve_asset_reference,
)
from app.dataplane.reverse.protocol.xai_chat import classify_line, raise_for_stream_error
from app.dataplane.reverse.runtime.endpoint_table import CHAT
from app.dataplane.reverse.transport.asset_upload import (
    FILE_SOURCE_IMAGINE_SELF,
    IMAGINE_REFERER,
    resolve_uploaded_asset_reference,
    upload_from_input,
)
from app.dataplane.reverse.transport.media import create_media_post
from app.products._chat_shared import _fail_sync, _feedback_kind, _quota_sync

from .video_config import _IMAGE_MEDIA_TYPE, _VIDEO_MEDIA_TYPE, _VideoArtifact, _VideoReference, _absolutize_video_url, _build_segment_lengths, _exception_message, _extract_model_response_file_attachments, _extract_streaming_video_response, _is_safe_video_url, _is_upstream_asset_content_url, _video_create_payload, _video_extend_payload, _video_extend_start_time


async def _stream_video_request(
    token: str,
    payload: dict[str, Any],
    *,
    referer: str,
    timeout_s: float,
) -> AsyncGenerator[str, None]:
    proxy = await get_proxy_runtime()
    lease = await proxy.acquire()
    headers = build_http_headers(
        token,
        content_type="application/json",
        origin="https://grok.com",
        referer=referer,
        lease=lease,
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
                f"Video upstream returned {response.status_code}",
                status=response.status_code,
                body=body,
            )
        async for line in response.aiter_lines():
            yield line


async def _prepare_video_reference(
    token: str, input_reference: dict[str, Any]
) -> _VideoReference:
    file_id = str(input_reference.get("file_id") or "").strip()
    image_input = str(input_reference.get("image_url") or "").strip()

    if file_id and image_input:
        raise ValidationError(
            "input_reference accepts only one of file_id or image_url",
            param="input_reference",
        )
    if file_id:
        raise ValidationError(
            "input_reference.file_id is not supported yet",
            param="input_reference.file_id",
        )
    if not image_input:
        raise ValidationError(
            "input_reference.image_url is required", param="input_reference.image_url"
        )

    if _is_upstream_asset_content_url(image_input):
        content_url = image_input
    else:
        try:
            uploaded_file_id, uploaded_file_uri = await upload_from_input(
                token,
                image_input,
                allowed_mime_prefixes=("image/",),
                file_source=FILE_SOURCE_IMAGINE_SELF,
                referer=IMAGINE_REFERER,
            )
            content_url = resolve_uploaded_asset_reference(
                token, uploaded_file_id, uploaded_file_uri
            )
        except ValidationError as exc:
            raise ValidationError(
                exc.message, param="input_reference.image_url"
            ) from exc
        except UpstreamError as exc:
            raise UpstreamError(
                f"Video input reference upload failed: {exc.message}",
                status=exc.status,
                body=exc.details.get("body", ""),
            ) from exc
        except Exception as exc:
            raise UpstreamError(f"Video input reference upload failed: {exc}") from exc

    post = await create_media_post(
        token,
        media_type=_IMAGE_MEDIA_TYPE,
        media_url=content_url,
        prompt="",
        referer="https://grok.com/imagine",
    )
    post_data = post.get("post")
    if not isinstance(post_data, dict):
        raise UpstreamError(
            "Video image reference create-post returned no post payload"
        )
    post_id = str(post_data.get("id") or "").strip()
    if not post_id:
        raise UpstreamError("Video image reference create-post returned no post id")
    return _VideoReference(content_url=content_url, post_id=post_id)


async def _prepare_video_references(
    token: str,
    input_references: list[dict[str, Any]],
) -> list[_VideoReference]:
    """Upload multiple video references concurrently and preserve order."""
    tasks = [
        _prepare_video_reference(token, ref)
        for ref in input_references
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    failures: list[tuple[int, BaseException]] = [
        (index, result)
        for index, result in enumerate(results)
        if isinstance(result, BaseException)
    ]
    if failures:
        index, exc = failures[0]
        message = f"Video input reference {index + 1} failed: {_exception_message(exc)}"
        if len(failures) > 1:
            message += f" ({len(failures)} references failed)"
        if isinstance(exc, ValidationError):
            raise ValidationError(message, param=exc.param) from exc
        if isinstance(exc, UpstreamError):
            raise UpstreamError(
                message,
                status=exc.status,
                body=exc.details.get("body", ""),
            ) from exc
        raise UpstreamError(message) from exc

    return [r for r in results if isinstance(r, _VideoReference)]


async def _collect_video_segment(
    *,
    token: str,
    payload: dict[str, Any],
    referer: str,
    timeout_s: float,
    progress_cb: Callable[[int], Awaitable[None]] | None = None,
) -> _VideoArtifact:
    final_url = ""
    final_asset_id = ""
    final_thumbnail = ""
    video_post_id = ""
    stream_data_items: list[str] = []

    async for line in _stream_video_request(
        token,
        payload,
        referer=referer,
        timeout_s=timeout_s,
    ):
        event_type, data = classify_line(line)
        if event_type == "done":
            break
        if event_type != "data" or not data:
            continue
        stream_data_items.append(data)
        try:
            obj = orjson.loads(data)
        except Exception:
            continue
        raise_for_stream_error(obj)

        stream = _extract_streaming_video_response(obj)
        if stream:
            try:
                progress = int(stream.get("progress") or 0)
            except (TypeError, ValueError):
                progress = 0
            if progress_cb is not None:
                await progress_cb(progress)

            video_post_id = str(
                stream.get("videoPostId")
                or stream.get("videoId")
                or video_post_id
                or ""
            ).strip()

            if progress >= 100 and not stream.get("moderated"):
                raw_url = stream.get("videoUrl")
                asset_id = stream.get("assetId")
                thumbnail = stream.get("thumbnailImageUrl")
                if isinstance(raw_url, str) and raw_url:
                    final_url = _absolutize_video_url(raw_url)
                if isinstance(asset_id, str) and asset_id:
                    final_asset_id = asset_id
                if isinstance(thumbnail, str) and thumbnail:
                    final_thumbnail = _absolutize_video_url(thumbnail)

        attachments = _extract_model_response_file_attachments(obj)
        if attachments and not final_asset_id:
            final_asset_id = attachments[0]

    if not final_url and final_asset_id:
        candidate = resolve_asset_reference(final_asset_id, "", user_id=None) or ""
        final_url = candidate if _is_safe_video_url(candidate) else ""

    if not final_url and final_asset_id:
        raise UpstreamError(
            "Video segment returned only assetId without a resolvable URL",
            body="\n".join(stream_data_items),
        )
    if not final_url:
        raise UpstreamError(
            "Video generation returned no final video URL",
            body="\n".join(stream_data_items),
        )

    return _VideoArtifact(
        video_url=final_url,
        video_post_id=video_post_id or final_asset_id,
        asset_id=final_asset_id,
        thumbnail_url=final_thumbnail,
    )


async def _generate_video_with_token(
    *,
    token: str,
    prompt: str,
    aspect_ratio: str,
    resolution_name: str,
    seconds: int,
    preset: str,
    timeout_s: float,
    input_references: list[dict[str, Any]] | None = None,
    progress_cb: Callable[[int], Awaitable[None]] | None = None,
) -> _VideoArtifact:
    references: list[_VideoReference] = []
    if input_references:
        references = await _prepare_video_references(token, input_references)
        parent_post_id = references[0].post_id
    else:
        post = await create_media_post(
            token,
            media_type=_VIDEO_MEDIA_TYPE,
            prompt=prompt,
            referer="https://grok.com/imagine",
        )
        post_data = post.get("post")
        if not isinstance(post_data, dict):
            raise UpstreamError("Video create-post returned no post payload")
        parent_post_id = str(post_data.get("id") or "").strip()
        if not parent_post_id:
            raise UpstreamError("Video create-post returned no post id")

    segments = _build_segment_lengths(seconds)
    total_segments = len(segments)
    artifact: _VideoArtifact | None = None
    extend_post_id = parent_post_id
    elapsed_seconds = 0

    for index, segment_length in enumerate(segments):
        if index == 0:
            payload = _video_create_payload(
                prompt=prompt,
                parent_post_id=parent_post_id,
                aspect_ratio=aspect_ratio,
                resolution_name=resolution_name,
                video_length=segment_length,
                preset=preset,
                image_references=[r.content_url for r in references]
                if references
                else None,
            )
            referer = "https://grok.com/imagine"
        else:
            payload = _video_extend_payload(
                prompt=prompt,
                parent_post_id=parent_post_id,
                extend_post_id=extend_post_id,
                aspect_ratio=aspect_ratio,
                resolution_name=resolution_name,
                video_length=segment_length,
                preset=preset,
                start_time_s=_video_extend_start_time(elapsed_seconds),
            )
            referer = f"https://grok.com/imagine/post/{parent_post_id}"

        async def _segment_progress(progress: int) -> None:
            if progress_cb is None:
                return
            scaled = int(
                ((index + (max(0, min(100, progress)) / 100.0)) / total_segments) * 100
            )
            await progress_cb(scaled)

        artifact = await _collect_video_segment(
            token=token,
            payload=payload,
            referer=referer,
            timeout_s=timeout_s,
            progress_cb=_segment_progress if progress_cb is not None else None,
        )
        if index == 0 and total_segments > 1:
            artifact.remixed_from_video_id = artifact.video_post_id or parent_post_id
        extend_post_id = artifact.video_post_id or artifact.asset_id or parent_post_id
        elapsed_seconds += segment_length

    if artifact is None:
        raise UpstreamError("Video generation returned no artifact")
    return artifact


async def _run_video_generation(
    *,
    model: str,
    prompt: str,
    aspect_ratio: str,
    resolution_name: str,
    seconds: int,
    preset: str = "custom",
    input_references: list[dict[str, Any]] | None = None,
    progress_cb: Callable[[int], Awaitable[None]] | None = None,
) -> _VideoArtifact:
    async def _runner(token: str, timeout_s: float) -> _VideoArtifact:
        return await _generate_video_with_token(
            token=token,
            prompt=prompt,
            aspect_ratio=aspect_ratio,
            resolution_name=resolution_name,
            seconds=seconds,
            preset=preset,
            timeout_s=timeout_s,
            input_references=input_references,
            progress_cb=progress_cb,
        )

    return await _run_video_with_account(
        model=model,
        resolution_name=resolution_name,
        runner=_runner,
    )


async def _run_video_with_account(
    *,
    model: str,
    resolution_name: str,
    runner: Callable[[str, float], Awaitable[Any]],
) -> Any:
    cfg = get_config()
    timeout_s = cfg.get_float("video.timeout", 180.0)
    resolved = model_aliases.resolve(model)
    if resolved is None:
        raise ValidationError(f"Model {model!r} is not a video model", param="model")
    spec = resolved.spec
    if not spec.is_video():
        raise ValidationError(f"Model {model!r} is not a video model", param="model")

    from app.dataplane.account import _directory as _acct_dir

    if _acct_dir is None:
        raise RateLimitError("Account directory not initialised")

    acct = await _acct_dir.reserve_video(
        pool_candidates=spec.pool_candidates(),
        resolution_name=resolution_name,
        now_s_override=now_s(),
    )
    if acct is None:
        raise RateLimitError("No available accounts for video generation")

    token = acct.token
    selected_mode_id = acct.mode_id
    success = False
    fail_exc: BaseException | None = None
    try:
        artifact = await runner(token, timeout_s)
        success = True
        return artifact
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
        await _acct_dir.feedback(token, kind, selected_mode_id)
        if success:
            asyncio.create_task(_quota_sync(token, selected_mode_id))
        else:
            asyncio.create_task(_fail_sync(token, selected_mode_id, fail_exc))
