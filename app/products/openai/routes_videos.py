"""Video generation and retrieval endpoints (/v1/videos*)."""

import mimetypes
from typing import Annotated, Literal
from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from app.platform.auth.middleware import verify_api_key
from app.platform.errors import ValidationError
from .schemas import (
    VideoGenerationRequest,
)

from . import router_support as support
from .router_support import _upload_to_data_uri, _TAG_VIDEOS, _VIDEO_ASPECT_RATIO_TO_SIZE, _set_request_log_state

router = APIRouter()


@router.post("/videos", tags=[_TAG_VIDEOS], dependencies=[Depends(verify_api_key)])
async def videos_create(
    request: Request,
    model: Annotated[str, Form(...)],
    prompt: Annotated[str, Form(...)],
    seconds: Annotated[int, Form()] = 6,
    size: Annotated[
        Literal["720x1280", "1280x720", "1024x1024", "1024x1792", "1792x1024"], Form()
    ] = "720x1280",
    resolution_name: Annotated[Literal["480p", "720p"] | None, Form()] = None,
    preset: Annotated[
        Literal["fun", "normal", "spicy", "custom"] | None, Form()
    ] = None,
    input_reference: Annotated[
        list[UploadFile] | None, File(alias="input_reference[]")
    ] = None,
    idempotency_key: Annotated[str | None, Form()] = None,
):
    from .video import create_video

    requested_model = model or "grok-video"
    resolved = await support._resolve_model_for_request(requested_model, request)
    if resolved is None or not resolved.spec.is_video():
        raise ValidationError(
            f"Model {requested_model!r} is not a video model", param="model"
        )
    _set_request_log_state(
        request,
        request_log_routing={"model": requested_model, "resolved_model": resolved.model},
        request_log_operation="video",
        request_log_streaming=False,
        request_log_usage={"media_output_seconds": max(0, seconds)},
    )

    references_payload = None
    if input_reference:
        references_payload = [
            {"image_url": await _upload_to_data_uri(f, param="input_reference")}
            for f in input_reference[:7]
        ]

    result = await create_video(
        model=resolved.model,
        prompt=prompt,
        seconds=seconds,
        size=size or "720x1280",
        resolution_name=resolution_name,
        preset=preset,
        input_references=references_payload,
        idempotency_key=idempotency_key or request.headers.get("Idempotency-Key"),
    )
    return JSONResponse(result)


def _video_json_references(req: VideoGenerationRequest) -> list[dict[str, str]] | None:
    if req.reference_audios:
        raise ValidationError(
            "reference_audios are not supported by this provider",
            param="reference_audios",
        )
    if req.video is not None:
        raise ValidationError(
            "video input is not supported by this provider",
            param="video",
        )

    references = []
    if req.image is not None:
        references.append(req.image)
    references.extend(req.reference_images or [])
    if len(references) > 7:
        raise ValidationError(
            "at most 7 reference_images are supported", param="reference_images"
        )
    if not references:
        return None

    result: list[dict[str, str]] = []
    for index, reference in enumerate(references):
        if reference.file_id:
            raise ValidationError(
                "reference image file_id is not supported yet",
                param=f"reference_images.{index}.file_id",
            )
        if not reference.url or not reference.url.strip():
            raise ValidationError(
                "reference image url is required",
                param=f"reference_images.{index}.url",
            )
        result.append({"image_url": reference.url.strip()})
    return result


@router.post(
    "/videos/generations",
    tags=[_TAG_VIDEOS],
    dependencies=[Depends(verify_api_key)],
)
async def videos_generations(
    req: VideoGenerationRequest,
    request: Request,
):
    from .video import create_video

    resolved = await support._resolve_model_for_request(req.model, request)
    if resolved is None or not resolved.spec.is_video():
        raise ValidationError(
            f"Model {req.model!r} is not a video model", param="model"
        )
    _set_request_log_state(
        request,
        request_log_routing={"model": req.model, "resolved_model": resolved.model},
        request_log_operation="video",
        request_log_streaming=False,
        request_log_usage={"media_output_seconds": max(0, req.duration or 6)},
    )

    size = "720x1280"
    if req.aspect_ratio:
        size = _VIDEO_ASPECT_RATIO_TO_SIZE.get(req.aspect_ratio.strip().lower(), "")
        if not size:
            raise ValidationError(
                "aspect_ratio must be one of [1:1, 9:16, 16:9]",
                param="aspect_ratio",
            )

    result = await create_video(
        model=resolved.model,
        prompt=req.prompt,
        seconds=req.duration,
        size=size,
        resolution_name=req.resolution,
        input_references=_video_json_references(req),
        idempotency_key=request.headers.get("Idempotency-Key"),
    )
    return JSONResponse(result)


@router.get(
    "/videos/{video_id}", tags=[_TAG_VIDEOS], dependencies=[Depends(verify_api_key)]
)
async def videos_retrieve(video_id: str):
    from .video import retrieve

    return JSONResponse(await retrieve(video_id))


@router.get(
    "/videos/{video_id}/content",
    tags=[_TAG_VIDEOS],
    dependencies=[Depends(verify_api_key)],
)
async def videos_content(video_id: str):
    from .video import _safe_video_filename, content_path

    path = await content_path(video_id)

    media_type = mimetypes.guess_type(path.name)[0] or "video/mp4"
    safe_name = _safe_video_filename(video_id, media_type)
    return FileResponse(path, media_type=media_type, filename=safe_name)
