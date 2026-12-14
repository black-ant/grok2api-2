"""Image generation and edit endpoints (/v1/images/*)."""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from app.platform.auth.middleware import verify_api_key
from app.platform.errors import ValidationError
from app.control.model.enums import ModeId
from .schemas import (
    ImageEditRequest,
    ImageGenerationRequest,
)

from . import router_support as support
from .router_support import _upload_to_data_uri, _ASPECT_RATIO_TO_SIZE, _TAG_IMAGES, _set_request_log_state, _validate_image_edit_n, _validate_image_n

router = APIRouter()






def _resolve_image_size(size: str | None, aspect_ratio: str | None) -> str:
    if aspect_ratio:
        normalized = aspect_ratio.strip().lower()
        mapped = _ASPECT_RATIO_TO_SIZE.get(normalized)
        if mapped is None:
            raise ValidationError(
                "aspect_ratio must be one of [1:1, 2:3, 3:2, 9:16, 16:9]",
                param="aspect_ratio",
            )
        return mapped
    return (size or "1024x1024").strip()




def _normalize_json_image_reference(value: object, *, param: str) -> str:
    if isinstance(value, dict):
        file_id = str(value.get("file_id") or "").strip()
        if file_id:
            raise ValidationError(
                "image.file_id is not supported yet", param=f"{param}.file_id"
            )
        value = value.get("url")
    if not isinstance(value, str) or not value.strip():
        raise ValidationError("image.url is required", param=param)
    return value.strip()


def _parse_form_int(value: object, *, default: int, param: str) -> int:
    if value is None or str(value).strip() == "":
        return default
    try:
        return int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValidationError("must be an integer", param=param) from exc


@router.post(
    "/images/generations", tags=[_TAG_IMAGES], dependencies=[Depends(verify_api_key)]
)
async def image_generations(req: ImageGenerationRequest, request: Request):
    resolved = await support._resolve_model_for_request(req.model, request)
    if resolved is None or not resolved.spec.is_image():
        raise ValidationError(
            f"Model {req.model!r} is not an image model", param="model"
        )
    _set_request_log_state(
        request,
        request_log_routing={"model": req.model, "resolved_model": resolved.model},
        request_log_operation="image",
        request_log_streaming=False,
        request_log_usage={"media_output_images": req.n or 1},
    )
    if req.stream:
        raise ValidationError(
            "streaming image generation is not supported by this provider",
            param="stream",
        )
    _validate_image_n(resolved.model, req.n or 1, param="n")

    from .images import generate as img_gen

    result = await img_gen(
        model=resolved.model,
        prompt=req.prompt,
        n=req.n or 1,
        size=_resolve_image_size(req.size, req.aspect_ratio),
        aspect_ratio=req.aspect_ratio,
        resolution=req.resolution,
        quality=req.quality,
        response_format=req.response_format or "url",
        stream=False,
        chat_format=False,
    )
    return JSONResponse(result)


@router.post(
    "/images/edits", tags=[_TAG_IMAGES], dependencies=[Depends(verify_api_key)]
)
async def image_edits(
    request: Request,
):
    content_type = request.headers.get("content-type", "").lower()
    image_inputs: list[str] = []
    mask: object = None
    aspect_ratio: str | None = None
    resolution: str | None = None
    quality: str | None = None
    stream = False

    if content_type.startswith("multipart/"):
        form = await request.form()
        model = str(form.get("model") or "").strip()
        prompt = str(form.get("prompt") or "")
        raw_images = form.getlist("image[]") or form.getlist("image")
        uploads = [item for item in raw_images if hasattr(item, "read")]
        if not uploads:
            raise ValidationError("image is required", param="image")
        mask = form.get("mask")
        n = _parse_form_int(form.get("n"), default=1, param="n")
        size = str(form.get("size") or "1024x1024")
        response_format = str(form.get("response_format") or "url")
        aspect_ratio = str(form.get("aspect_ratio") or "") or None
        resolution = str(form.get("resolution") or "") or None
        quality = str(form.get("quality") or "") or None
        image_inputs = [
            await _upload_to_data_uri(item, param=f"image.{index}")
            for index, item in enumerate(uploads)
        ]
    elif content_type.startswith("application/json"):
        try:
            payload = ImageEditRequest.model_validate(await request.json())
        except Exception as exc:
            raise ValidationError("Invalid image edit request", param="body") from exc
        model = payload.model
        prompt = payload.prompt
        raw_images = payload.image if isinstance(payload.image, list) else [payload.image]
        image_inputs = [
            _normalize_json_image_reference(item, param=f"image.{index}")
            for index, item in enumerate(raw_images)
        ]
        mask = payload.mask
        n = payload.n or 1
        size = payload.size or "1024x1024"
        response_format = payload.response_format or "url"
        aspect_ratio = payload.aspect_ratio
        resolution = payload.resolution
        quality = payload.quality
        stream = bool(payload.stream)
    else:
        raise ValidationError(
            "images/edits requires multipart/form-data or application/json",
            param="Content-Type",
        )

    resolved = await support._resolve_model_for_request(model, request)
    if resolved is None or not resolved.spec.is_image_edit():
        raise ValidationError(
            f"Model {model!r} is not an image-edit model", param="model"
        )
    _set_request_log_state(
        request,
        request_log_routing={"model": model, "resolved_model": resolved.model},
        request_log_operation="image_edit",
        request_log_streaming=False,
        request_log_usage={
            "media_input_images": len(image_inputs),
            "media_output_images": n,
        },
    )

    if mask is not None:
        raise ValidationError("mask is not supported yet", param="mask")
    if stream:
        raise ValidationError(
            "streaming image editing is not supported by this provider",
            param="stream",
        )
    if (
        aspect_ratio
        and resolved.spec.mode_id != ModeId.CONSOLE
        and aspect_ratio.strip() != "1:1"
    ):
        raise ValidationError(
            "image editing currently supports only aspect_ratio 1:1",
            param="aspect_ratio",
        )
    _validate_image_edit_n(n, param="n", model=resolved.model)

    from .images import edit as img_edit

    # Wrap input into a single-message conversation.
    content = [{"type": "text", "text": prompt}]
    content.extend(
        {"type": "image_url", "image_url": {"url": image_input}}
        for image_input in image_inputs
    )
    messages = [{"role": "user", "content": content}]
    result = await img_edit(
        model=resolved.model,
        messages=messages,
        n=n,
        size=size,
        aspect_ratio=aspect_ratio,
        resolution=resolution,
        quality=quality,
        response_format=response_format,
        stream=False,
        chat_format=False,
    )
    return JSONResponse(result)
