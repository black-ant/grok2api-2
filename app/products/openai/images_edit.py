"""Image edit entry point and reference preparation."""

import asyncio
import time
from typing import Any, AsyncGenerator
import orjson
from app.platform.config.snapshot import get_config
from app.platform.errors import RateLimitError, UpstreamError, ValidationError
from app.platform.runtime.clock import now_s
from app.control.model.registry import resolve as resolve_model
from app.control.account.enums import FeedbackKind
from app.dataplane.reverse.protocol.xai_image_edit import (
    IMAGE_POST_MEDIA_TYPE,
)
from app.dataplane.reverse.transport.asset_upload import (
    FILE_SOURCE_IMAGINE_SELF,
    IMAGINE_REFERER,
    resolve_uploaded_asset_reference,
    upload_from_input,
)
from app.dataplane.reverse.transport.media import create_media_post
from ._format import (
    make_chat_response,
    make_response_id,
    make_stream_chunk,
    make_thinking_chunk,
)
from app.products._chat_shared import (
    _fail_sync,
    _feedback_kind,
    _quota_sync,
)

from .images_common import _console_image_content, _console_image_stream, _is_console_image_model, _normalize_response_format, _output_content, _run_console_image_request
from .images_lite import _append_reason_update, _clamp_progress, _completed_items, _compute_progress_percent, _progress_reason_delta
from .images_edit_stream import _EDIT_MAX_N, _EditReference, _collect_edit_images, _normalize_edit_inputs, _normalize_edit_size, _replace_edit_image_placeholders


async def _prepare_edit_reference(
    token: str, image_input: str, index: int
) -> _EditReference:
    """Upload one edit reference and resolve it to the upstream content URL."""
    try:
        file_id, file_uri = await upload_from_input(
            token,
            image_input,
            allowed_mime_prefixes=("image/",),
            file_source=FILE_SOURCE_IMAGINE_SELF,
            referer=IMAGINE_REFERER,
        )
        return _EditReference(
            file_id=file_id,
            content_url=resolve_uploaded_asset_reference(token, file_id, file_uri),
        )
    except ValidationError as exc:
        raise ValidationError(exc.message, param=f"image.{index}") from exc
    except UpstreamError as exc:
        raise UpstreamError(
            f"Image edit reference {index + 1} upload failed: {exc.message}",
            status=exc.status,
            body=exc.details.get("body", ""),
        ) from exc
    except Exception as exc:
        raise UpstreamError(f"Image edit reference {index + 1} upload failed: {exc}") from exc


async def _prepare_edit_references(
    token: str, image_inputs: list[str]
) -> list[_EditReference]:
    """Upload edit references concurrently and preserve caller order."""
    results: list[_EditReference | None] = [None] * len(image_inputs)

    async def _runner(index: int, image_input: str) -> None:
        results[index] = await _prepare_edit_reference(token, image_input, index)

    async with asyncio.TaskGroup() as tg:
        for index, image_input in enumerate(image_inputs):
            tg.create_task(_runner(index, image_input), name=f"image-edit-ref-{index}")

    return [result for result in results if result is not None]


def _extract_edit_prompt_and_inputs(messages: list[dict]) -> tuple[str, list[str]]:
    """Extract the final prompt and ordered image references from messages."""
    prompt = ""
    image_inputs: list[str] = []

    for msg in messages:
        content = msg.get("content", "")
        if isinstance(content, str) and content.strip():
            prompt = content.strip()
            continue
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                text = (block.get("text") or "").strip()
                if text:
                    prompt = text
            elif btype == "image_url":
                url = (block.get("image_url") or {}).get("url", "")
                if url:
                    image_inputs.append(url)

    if not prompt:
        raise ValidationError("Image edit requires a non-empty text prompt", param="messages")
    return prompt, _normalize_edit_inputs(image_inputs)


async def edit(
    *,
    model:           str,
    messages:        list[dict],
    n:               int  = 1,
    size:            str  = "1024x1024",
    response_format: str  = "url",
    aspect_ratio:    str | None = None,
    resolution:      str | None = None,
    quality:         str | None = None,
    stream:          bool = False,
    chat_format:     bool = False,
) -> dict | AsyncGenerator[str, None]:
    """Edit images via media/post/create + imagine-image-edit chat payload."""
    cfg = get_config()
    spec = resolve_model(model)
    if _is_console_image_model(spec):
        from app.dataplane.reverse.protocol.xai_console_media import (
            normalize_image_quality,
            normalize_image_ratio,
            normalize_image_resolution,
            validate_https_or_data_url,
        )
        from app.dataplane.reverse.transport.console_media import edit_image

        if not 1 <= n <= 10:
            raise ValidationError("n must be between 1 and 10", param="n")
        prompt, image_inputs = _extract_edit_prompt_and_inputs(messages)
        image_inputs = image_inputs[-3:]
        if not image_inputs or any(
            not validate_https_or_data_url(item, "image") for item in image_inputs
        ):
            raise ValidationError(
                "Console image editing requires 1 to 3 HTTPS or image data URLs",
                param="image",
            )
        try:
            ratio = normalize_image_ratio(aspect_ratio, size)
            normalized_resolution = normalize_image_resolution(resolution)
            normalized_quality = normalize_image_quality(model, quality)
        except ValueError as exc:
            raise ValidationError(str(exc), param="image") from exc
        response_id = make_response_id()

        async def _request(token: str) -> dict[str, Any]:
            return await edit_image(
                token,
                model=model,
                prompt=prompt,
                image_urls=image_inputs,
                count=n,
                response_format=response_format,
                aspect_ratio=ratio,
                resolution=normalized_resolution,
                quality=normalized_quality,
            )

        if stream:
            async def _stream() -> AsyncGenerator[str, None]:
                result = await _run_console_image_request(spec=spec, runner=_request)
                async for chunk in _console_image_stream(
                    model=model,
                    result=result,
                    response_id=response_id,
                ):
                    yield chunk

            return _stream()

        result = await _run_console_image_request(spec=spec, runner=_request)
        if not chat_format:
            return result
        contents = [
            _console_image_content(item)
            for item in result.get("data", [])
            if isinstance(item, dict)
        ]
        return make_chat_response(
            model,
            "\n\n".join(item for item in contents if item),
            prompt_content=prompt,
            response_id=response_id,
        )
    timeout_s = cfg.get_float("chat.timeout", 120.0)
    if not (1 <= n <= _EDIT_MAX_N):
        raise ValidationError("image edit n must be between 1 and 2", param="n")
    _normalize_edit_size(size)

    prompt, image_inputs = _extract_edit_prompt_and_inputs(messages)

    from app.dataplane.account import _directory as _acct_dir
    if _acct_dir is None:
        raise RateLimitError("Account directory not initialised")

    acct = await _acct_dir.reserve_image_edit(
        pool_candidates = spec.pool_candidates(),
        now_s_override  = now_s(),
    )
    if acct is None:
        raise RateLimitError("No available accounts for image edit")

    token       = acct.token
    selected_mode_id = acct.mode_id
    response_id = make_response_id()
    edit_prompt = prompt

    try:
        edit_references = await _prepare_edit_references(token, image_inputs)
        if not edit_references:
            raise UpstreamError("All image uploads failed; cannot proceed with image edit")
        edit_prompt = _replace_edit_image_placeholders(prompt, edit_references)
        image_references = [ref.content_url for ref in edit_references]

        post = await create_media_post(
            token,
            media_type=IMAGE_POST_MEDIA_TYPE,
            prompt=edit_prompt,
        )
        post_data = post.get("post")
        if not isinstance(post_data, dict):
            raise UpstreamError("Image edit create-post returned no post payload")
        parent_post_id = str(post_data.get("id") or "").strip()
        if not parent_post_id:
            raise UpstreamError("Image edit create-post returned no post id")
        post_prompt = post_data.get("originalPrompt") or post_data.get("prompt")
        if isinstance(post_prompt, str) and post_prompt.strip():
            edit_prompt = post_prompt.strip()
    except Exception:
        await _acct_dir.release(acct)
        raise

    if stream:
        async def _sse_stream() -> AsyncGenerator[str, None]:
            success = False
            fail_exc: BaseException | None = None
            progress_map: dict[int, int] = {}
            last_progress = -1
            queue: asyncio.Queue[tuple[int, int]] = asyncio.Queue()
            try:
                async def _progress(index: int, progress: int) -> None:
                    progress_map[index] = _clamp_progress(progress)
                    await queue.put((
                        _compute_progress_percent(progress_map, n),
                        _completed_items(progress_map),
                    ))

                task = asyncio.create_task(
                    _collect_edit_images(
                        token=token,
                        prompt=edit_prompt,
                        image_references=image_references,
                        parent_post_id=parent_post_id,
                        requested_n=n,
                        response_format=response_format,
                        timeout_s=timeout_s,
                        progress_cb=_progress,
                    )
                )
                while not task.done() or not queue.empty():
                    try:
                        aggregate, completed = await asyncio.wait_for(queue.get(), timeout=0.1)
                    except asyncio.TimeoutError:
                        continue
                    if chat_format and aggregate > last_progress:
                        last_progress = aggregate
                        chunk = make_thinking_chunk(
                            response_id,
                            model,
                            _progress_reason_delta(
                                "图片",
                                aggregate,
                                completed=completed,
                                total=n,
                            ),
                        )
                        yield f"data: {orjson.dumps(chunk).decode()}\n\n"
                images = await task
                for image in images:
                    content = _output_content(image, chat_format=chat_format)
                    chunk   = make_stream_chunk(response_id, model, content)
                    yield f"data: {orjson.dumps(chunk).decode()}\n\n"

                final = make_stream_chunk(response_id, model, "", is_final=True)
                yield f"data: {orjson.dumps(final).decode()}\n\n"
                yield "data: [DONE]\n\n"
                success = True
            except BaseException as exc:
                fail_exc = exc
                raise
            finally:
                await _acct_dir.release(acct)
                kind = FeedbackKind.SUCCESS if success else _feedback_kind(fail_exc) if fail_exc else FeedbackKind.SERVER_ERROR
                await _acct_dir.feedback(token, kind, selected_mode_id)
                if success:
                    asyncio.create_task(_quota_sync(token, selected_mode_id))
                else:
                    asyncio.create_task(_fail_sync(token, selected_mode_id, fail_exc))

        return _sse_stream()

    success = False
    fail_exc: BaseException | None = None
    reasoning_updates: list[str] = []
    progress_map: dict[int, int] = {}
    try:
        async def _progress(index: int, progress: int) -> None:
            progress_map[index] = _clamp_progress(progress)
            if chat_format:
                _append_reason_update(
                    reasoning_updates,
                    "图片",
                    _compute_progress_percent(progress_map, n),
                    completed=_completed_items(progress_map),
                    total=n,
                )

        images = await _collect_edit_images(
            token=token,
            prompt=edit_prompt,
            image_references=image_references,
            parent_post_id=parent_post_id,
            requested_n=n,
            response_format=response_format,
            timeout_s=timeout_s,
            progress_cb=_progress,
        )
        success = True
    except BaseException as exc:
        fail_exc = exc
        raise
    finally:
        await _acct_dir.release(acct)
        kind = FeedbackKind.SUCCESS if success else _feedback_kind(fail_exc) if fail_exc else FeedbackKind.SERVER_ERROR
        await _acct_dir.feedback(token, kind, selected_mode_id)
        if success:
            asyncio.create_task(_quota_sync(token, selected_mode_id))
        else:
            asyncio.create_task(_fail_sync(token, selected_mode_id, fail_exc))

    if chat_format:
        content = "\n\n".join(image.markdown_value for image in images)
        reasoning = "\n".join(reasoning_updates) if reasoning_updates else None
        return make_chat_response(
            model,
            content,
            prompt_content=prompt,
            response_id=response_id,
            reasoning_content=reasoning,
        )

    data_list = [
        {"b64_json": image.api_value}
        if _normalize_response_format(response_format) == "b64_json"
        else {"url": image.api_value}
        for image in images
    ]
    return {"created": int(time.time()), "data": data_list}
