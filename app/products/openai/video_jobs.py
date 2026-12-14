"""In-memory video job store (status, expiry, idempotency)."""

from dataclasses import dataclass
import asyncio
from pathlib import Path
from typing import Any
from app.platform.errors import (
    AppError,
    ErrorKind,
    ValidationError,
)

from .video_config import _VIDEO_JOB_TTL_S, _VIDEO_OBJECT


@dataclass(slots=True)
class _VideoJob:
    id: str
    model: str
    prompt: str
    seconds: str
    size: str
    quality: str
    created_at: int
    status: str = "queued"
    progress: int = 0
    completed_at: int | None = None
    error: dict[str, Any] | None = None
    remixed_from_video_id: str | None = None
    video_url: str = ""
    content_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "object": _VIDEO_OBJECT,
            "created_at": self.created_at,
            "status": self.status,
            "model": self.model,
            "progress": self.progress,
            "prompt": self.prompt,
            "seconds": self.seconds,
            "size": self.size,
            "quality": self.quality,
        }
        if self.completed_at is not None:
            payload["completed_at"] = self.completed_at
        if self.error is not None:
            payload["error"] = self.error
        if self.remixed_from_video_id:
            payload["remixed_from_video_id"] = self.remixed_from_video_id
        return payload


_VIDEO_JOBS: dict[str, _VideoJob] = {}


_VIDEO_IDEMPOTENCY: dict[str, tuple[str, str]] = {}


_VIDEO_JOBS_LOCK = asyncio.Lock()


async def _put_video_job(
    job: _VideoJob,
    *,
    idempotency_key: str | None = None,
    request_signature: str = "",
) -> _VideoJob | None:
    async with _VIDEO_JOBS_LOCK:
        if idempotency_key:
            previous = _VIDEO_IDEMPOTENCY.get(idempotency_key)
            if previous:
                previous_signature, previous_job_id = previous
                previous_job = _VIDEO_JOBS.get(previous_job_id)
                if previous_job is not None:
                    if previous_signature != request_signature:
                        raise ValidationError(
                            "Idempotency-Key was already used with a different video request",
                            param="Idempotency-Key",
                        )
                    return previous_job
                _VIDEO_IDEMPOTENCY.pop(idempotency_key, None)
        _VIDEO_JOBS[job.id] = job
        if idempotency_key:
            _VIDEO_IDEMPOTENCY[idempotency_key] = (request_signature, job.id)
    return None


async def get_video_job(video_id: str) -> _VideoJob | None:
    async with _VIDEO_JOBS_LOCK:
        return _VIDEO_JOBS.get(video_id)


async def _expire_video_job(video_id: str, ttl_s: int = _VIDEO_JOB_TTL_S) -> None:
    await asyncio.sleep(ttl_s)
    async with _VIDEO_JOBS_LOCK:
        _VIDEO_JOBS.pop(video_id, None)
        for key, (_, job_id) in list(_VIDEO_IDEMPOTENCY.items()):
            if job_id == video_id:
                _VIDEO_IDEMPOTENCY.pop(key, None)


async def _set_job_status(
    job: _VideoJob, *, status: str, progress: int | None = None
) -> None:
    async with _VIDEO_JOBS_LOCK:
        job.status = status
        if progress is not None:
            job.progress = max(0, min(100, progress))


def _job_error_payload(message: str) -> dict[str, Any]:
    return {"code": "video_generation_failed", "message": message}


async def content_path(video_id: str) -> Path:
    job = await get_video_job(video_id)
    if job is None:
        raise ValidationError(f"Video {video_id!r} not found", param="video_id")
    if job.status != "completed" or not job.content_path:
        raise AppError(
            "Video content is not ready yet",
            kind=ErrorKind.VALIDATION,
            code="video_not_ready",
            status=409,
        )
    path = Path(job.content_path)
    if not path.exists():
        raise ValidationError(
            f"Video content for {video_id!r} not found", param="video_id"
        )
    return path
