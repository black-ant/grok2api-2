"""Locally cached media file endpoints (/v1/files/*)."""

from fastapi import APIRouter, Query
from fastapi.responses import FileResponse
from app.platform.errors import ValidationError
from app.platform.storage import image_files_dir, video_files_dir

from .router_support import _TAG_FILES

router = APIRouter()


@router.get("/files/video", tags=[_TAG_FILES])
async def serve_video(id: str = Query(..., description="Video file ID")):
    """Serve a locally cached video by file ID."""
    import re

    if not re.fullmatch(r"[0-9a-f\-]{16,36}", id):
        raise ValidationError("Invalid file ID", param="id")

    media_types = {
        ".mp4": "video/mp4",
        ".webm": "video/webm",
        ".mov": "video/quicktime",
        ".m4v": "video/x-m4v",
        ".avi": "video/x-msvideo",
        ".mkv": "video/x-matroska",
    }
    for suffix, media_type in media_types.items():
        path = video_files_dir() / f"{id}{suffix}"
        if path.is_file():
            return FileResponse(path, media_type=media_type)

    raise ValidationError(f"Video {id!r} not found", param="id")


@router.get("/files/image", tags=[_TAG_FILES])
async def serve_image(id: str = Query(..., description="Image file ID")):
    """Serve a locally cached image by file ID."""
    import re

    if not re.fullmatch(r"[0-9a-f\-]{16,36}", id):
        raise ValidationError("Invalid file ID", param="id")

    img_dir = image_files_dir()
    for ext in (".jpg", ".png"):
        path = img_dir / f"{id}{ext}"
        if path.exists():
            mime = "image/png" if ext == ".png" else "image/jpeg"
            return FileResponse(path, media_type=mime)

    raise ValidationError(f"Image {id!r} not found", param="id")


@router.get("/media/images/{asset_id}", tags=[_TAG_FILES])
async def serve_archived_image(asset_id: str):
    """Compatibility alias for archived image assets."""
    return await serve_image(id=asset_id)


@router.get("/media/videos/{asset_id}", tags=[_TAG_FILES])
async def serve_archived_video(asset_id: str):
    """Compatibility alias for archived video assets."""
    return await serve_video(id=asset_id)
