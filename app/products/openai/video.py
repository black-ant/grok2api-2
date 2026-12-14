"""Video API entry points (/v1/videos*, chat media completions)."""

import asyncio
import hashlib
import time
import uuid
from typing import Any, AsyncGenerator, Awaitable, Callable
import orjson
from app.platform.config.snapshot import get_config
from app.platform.errors import (
    RateLimitError,
    UpstreamError,
    ValidationError,
)
from app.platform.logging.logger import logger
from app.platform.runtime.clock import now_s
from app.control.account.enums import FeedbackKind
from app.control.model import aliases as model_aliases
from app.control.model.enums import ModeId
from app.control.model.registry import resolve as resolve_model
from ._format import (
    make_chat_response,
    make_response_id,
    make_stream_chunk,
    make_thinking_chunk,
)
from app.products._chat_shared import _fail_sync, _feedback_kind, _quota_sync

from .video_config import _VIDEO_QUALITY, _VideoArtifact, _coerce_seconds, _download_video_bytes, _exception_message, _is_video_retryable, _normalize_idempotency_key, _progress_reason, _progress_reason_delta, _resolve_video_output, _resolve_video_preset, _resolve_video_resolution_name, _resolve_video_size, _save_video_bytes, _video_attempt_limit, _video_request_signature, validate_video_length
from .video_jobs import _VIDEO_JOBS_LOCK, _VideoJob, _expire_video_job, _job_error_payload, _put_video_job, _set_job_status, get_video_job
from .video_generation import _generate_video_with_token, _run_video_with_account


async def _run_video_job(
    job: _VideoJob,
    *,
    size: str,
    resolution_name: str | None,
    prompt: str,
    seconds: int,
    preset: str | None,
    input_references: list[dict[str, Any]] | None = None,
) -> None:
    try:
        await _set_job_status(job, status="in_progress", progress=1)
        spec = resolve_model(job.model)
        aspect_ratio, default_resolution_name = _resolve_video_size(size)
        resolved_resolution_name = _resolve_video_resolution_name(
            resolution_name,
            default=default_resolution_name,
        )
        resolved_preset = _resolve_video_preset(preset)

        from app.dataplane.account import _directory as _acct_dir

        if _acct_dir is None:
            raise RateLimitError("Account directory not initialised")

        excluded_tokens: list[str] = []
        artifact: _VideoArtifact | None = None
        raw = b""
        mime = "video/mp4"
        last_error: BaseException | None = None
        max_attempts = _video_attempt_limit()

        for attempt in range(max_attempts):
            if spec.mode_id == ModeId.CONSOLE:
                acct = await _acct_dir.reserve(
                    pool_candidates=spec.pool_candidates(),
                    mode_id=int(spec.mode_id),
                    exclude_tokens=excluded_tokens,
                    now_s_override=now_s(),
                )
            else:
                acct = await _acct_dir.reserve_video(
                    pool_candidates=spec.pool_candidates(),
                    resolution_name=resolved_resolution_name,
                    exclude_tokens=excluded_tokens,
                    now_s_override=now_s(),
                )
            if acct is None:
                if last_error is not None:
                    raise last_error
                raise RateLimitError("No available accounts for video generation")

            token = acct.token
            selected_mode_id = acct.mode_id
            success = False
            fail_exc: BaseException | None = None
            try:
                cfg = get_config()
                timeout_s = cfg.get_float("video.timeout", 180.0)

                async def _progress(progress: int) -> None:
                    await _set_job_status(
                        job, status="in_progress", progress=max(1, progress)
                    )

                if spec.mode_id == ModeId.CONSOLE:
                    from app.dataplane.reverse.transport.console_media import generate_video

                    reference_urls = [
                        str(item.get("image_url") or "").strip()
                        for item in (input_references or [])
                        if isinstance(item, dict) and str(item.get("image_url") or "").strip()
                    ]
                    video_url, _ = await generate_video(
                        token,
                        model=job.model,
                        prompt=prompt,
                        duration=seconds,
                        aspect_ratio=aspect_ratio,
                        resolution=resolved_resolution_name,
                        reference_urls=reference_urls or None,
                        progress=_progress,
                    )
                    artifact = _VideoArtifact(
                        video_url=video_url,
                        video_post_id="",
                        asset_id="",
                        thumbnail_url="",
                    )
                else:
                    artifact = await _generate_video_with_token(
                        token=token,
                        prompt=prompt,
                        aspect_ratio=aspect_ratio,
                        resolution_name=resolved_resolution_name,
                        seconds=seconds,
                        preset=resolved_preset,
                        timeout_s=timeout_s,
                        input_references=input_references,
                        progress_cb=_progress,
                    )
                raw, mime = await _download_video_bytes(token, artifact.video_url)
                success = True
            except BaseException as exc:
                fail_exc = exc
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

            if fail_exc is None:
                break

            last_error = fail_exc
            if not _is_video_retryable(fail_exc) or attempt + 1 >= max_attempts:
                raise fail_exc
            if token not in excluded_tokens:
                excluded_tokens.append(token)
            delay_s = max(0.0, get_config().get_float("video.retry_delay_sec", 0.5))
            if delay_s:
                await asyncio.sleep(min(5.0, delay_s * (2**attempt)))

        if artifact is None:
            raise last_error or UpstreamError("Video generation returned no artifact")

        path = _save_video_bytes(raw, job.id, mime)
        async with _VIDEO_JOBS_LOCK:
            job.status = "completed"
            job.progress = 100
            job.completed_at = int(time.time())
            job.video_url = artifact.video_url
            job.content_path = str(path)
            job.remixed_from_video_id = artifact.remixed_from_video_id
    except Exception as exc:
        logger.exception("video job failed: job_id={} error={}", job.id, exc)
        async with _VIDEO_JOBS_LOCK:
            job.status = "failed"
            job.error = _job_error_payload(_exception_message(exc))


async def create_video(
    *,
    model: str,
    prompt: str,
    seconds: str | int | None = None,
    size: str | None = None,
    resolution_name: str | None = None,
    preset: str | None = None,
    input_references: list[dict[str, Any]] | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    resolved = model_aliases.resolve(model)
    if resolved is None or not resolved.spec.is_video():
        raise ValidationError(f"Model {model!r} is not a video model", param="model")
    real_model = resolved.model

    cleaned_prompt = (prompt or "").strip()
    if not cleaned_prompt:
        raise ValidationError("prompt cannot be empty", param="prompt")

    normalized_seconds = _coerce_seconds(seconds)
    if resolved.spec.mode_id == ModeId.CONSOLE:
        if not 1 <= normalized_seconds <= 15:
            raise ValidationError("Console video duration must be between 1 and 15 seconds", param="duration")
    else:
        validate_video_length(normalized_seconds)
    normalized_size = (size or "720x1280").strip()
    _aspect_ratio, default_resolution_name = _resolve_video_size(normalized_size)
    _resolve_video_resolution_name(resolution_name, default=default_resolution_name)
    _resolve_video_preset(preset)
    normalized_idempotency_key = _normalize_idempotency_key(idempotency_key)
    request_signature = _video_request_signature(
        model=real_model,
        prompt=cleaned_prompt,
        seconds=normalized_seconds,
        size=normalized_size,
        resolution_name=resolution_name,
        preset=preset,
        input_references=input_references,
    )

    job = _VideoJob(
        id=f"video_{uuid.uuid4().hex}",
        model=real_model,
        prompt=cleaned_prompt,
        seconds=str(normalized_seconds),
        size=normalized_size,
        quality=_VIDEO_QUALITY,
        created_at=int(time.time()),
    )
    existing_job = await _put_video_job(
        job,
        idempotency_key=normalized_idempotency_key,
        request_signature=request_signature,
    )
    if existing_job is not None:
        return existing_job.to_dict()
    asyncio.create_task(
        _run_video_job(
            job,
            size=normalized_size,
            resolution_name=resolution_name,
            prompt=cleaned_prompt,
            seconds=normalized_seconds,
            preset=preset,
            input_references=input_references,
        )
    )
    asyncio.create_task(_expire_video_job(job.id))
    return job.to_dict()


async def retrieve(video_id: str) -> dict[str, Any]:
    job = await get_video_job(video_id)
    if job is None:
        raise ValidationError(f"Video {video_id!r} not found", param="video_id")
    return job.to_dict()


def _extract_video_prompt_and_reference(
    messages: list[dict],
) -> tuple[str, list[dict[str, Any]] | None]:
    prompt = ""
    reference_urls: list[str] = []

    for msg in reversed(messages):
        content = msg.get("content", "")
        if isinstance(content, str) and content.strip():
            prompt = content.strip()
            if prompt:
                break
            continue
        if not isinstance(content, list):
            continue

        text_parts: list[str] = []
        block_references: list[str] = []
        for item in content:
            if not isinstance(item, dict):
                continue
            item_type = item.get("type")
            if item_type == "text":
                text = str(item.get("text") or "").strip()
                if text:
                    text_parts.append(text)
            elif item_type == "image_url":
                image_url = item.get("image_url")
                if isinstance(image_url, dict):
                    url = str(image_url.get("url") or "").strip()
                    if url:
                        block_references.append(url)
                elif isinstance(image_url, str) and image_url.strip():
                    block_references.append(image_url.strip())

        if text_parts:
            prompt = " ".join(text_parts)
        if block_references and not reference_urls:
            reference_urls = block_references
        if prompt:
            break

    if not prompt:
        raise ValidationError("Video prompt cannot be empty", param="messages")

    input_references: list[dict[str, Any]] | None = None
    if reference_urls:
        input_references = [{"image_url": url} for url in reference_urls[:7]]
    return prompt, input_references


async def completions(
    *,
    model: str,
    messages: list[dict],
    stream: bool | None = None,
    seconds: int = 6,
    size: str = "720x1280",
    resolution_name: str | None = None,
    preset: str | None = None,
) -> dict | AsyncGenerator[str, None]:
    """Chat-completions video support on top of the same core flow."""
    resolved = model_aliases.resolve(model)
    if resolved is None or not resolved.spec.is_video():
        raise ValidationError(f"Model {model!r} is not a video model", param="model")
    if resolved.spec.mode_id == ModeId.CONSOLE:
        if not 1 <= seconds <= 15:
            raise ValidationError("Console video duration must be between 1 and 15 seconds", param="seconds")
    else:
        validate_video_length(seconds)
    aspect_ratio, default_resolution_name = _resolve_video_size(size)
    resolved_resolution_name = _resolve_video_resolution_name(
        resolution_name,
        default=default_resolution_name,
    )
    resolved_preset = _resolve_video_preset(preset)
    prompt, input_references = _extract_video_prompt_and_reference(messages)

    cfg = get_config()
    is_stream = stream if stream is not None else cfg.get_bool("features.stream", False)
    response_id = make_response_id()

    async def _run(progress_cb: Callable[[int], Awaitable[None]] | None = None) -> str:
        async def _runner(token: str, timeout_s: float) -> str:
            artifact = await _generate_video_with_token(
                token=token,
                prompt=prompt,
                aspect_ratio=aspect_ratio,
                resolution_name=resolved_resolution_name,
                seconds=seconds,
                preset=resolved_preset,
                timeout_s=timeout_s,
                input_references=input_references,
                progress_cb=progress_cb,
            )
            file_id = hashlib.sha1(artifact.video_url.encode("utf-8")).hexdigest()[:32]
            return await _resolve_video_output(
                token=token,
                url=artifact.video_url,
                file_id=file_id,
            )

        return await _run_video_with_account(
            model=model,
            resolution_name=resolved_resolution_name,
            runner=_runner,
        )

    if is_stream:

        async def _sse() -> AsyncGenerator[str, None]:
            queue: asyncio.Queue[int] = asyncio.Queue()
            last_progress = -1

            async def _progress(progress: int) -> None:
                await queue.put(max(0, min(100, progress)))

            task = asyncio.create_task(_run(progress_cb=_progress))
            while not task.done() or not queue.empty():
                try:
                    progress = await asyncio.wait_for(queue.get(), timeout=0.1)
                except asyncio.TimeoutError:
                    continue
                if progress > last_progress:
                    last_progress = progress
                    chunk = make_thinking_chunk(
                        response_id, model, _progress_reason_delta(progress)
                    )
                    yield f"data: {orjson.dumps(chunk).decode()}\n\n"

            content = await task
            chunk = make_stream_chunk(response_id, model, content)
            yield f"data: {orjson.dumps(chunk).decode()}\n\n"
            final = make_stream_chunk(response_id, model, "", is_final=True)
            yield f"data: {orjson.dumps(final).decode()}\n\n"
            yield "data: [DONE]\n\n"

        return _sse()

    progress_updates: list[str] = []

    async def _progress(progress: int) -> None:
        reason = _progress_reason(progress)
        if not progress_updates or progress_updates[-1] != reason:
            progress_updates.append(reason)

    content = await _run(progress_cb=_progress)
    reasoning = "\n".join(progress_updates) if progress_updates else None
    return make_chat_response(
        model,
        content,
        prompt_content=prompt,
        response_id=response_id,
        reasoning_content=reasoning,
    )


# Kept importable from this module by routers/tests (public surface).
from .video_config import (  # noqa: E402,F401
    _build_segment_lengths,
)
from .video_jobs import content_path  # noqa: E402,F401

__all__ = [
    "create_video",
    "retrieve",
    "content_path",
    "validate_video_length",
    "completions",
    "_build_segment_lengths",
    "_resolve_video_size",
]
