"""Module-level media cache API (singleton + convenience wrappers)."""

import asyncio
from pathlib import Path

from .media_cache import LocalMediaCacheStore, MediaType


local_media_cache = LocalMediaCacheStore()


def save_local_image(raw: bytes, mime: str, file_id: str) -> str:
    """Persist an image to local cache and return the file ID."""
    return local_media_cache.save_image(raw, mime, file_id)


def save_local_video(
    raw: bytes,
    file_id: str,
    mime: str = "video/mp4",
) -> Path:
    """Persist a video to local cache and return the file path."""
    return local_media_cache.save_video(raw, file_id, mime)


def clear_local_media_files(media_type: MediaType) -> int:
    """Delete all local media files for the requested type."""
    return local_media_cache.clear(media_type)


def delete_local_media_file(media_type: MediaType, name: str) -> bool:
    """Delete one local media file by file name."""
    return local_media_cache.delete(media_type, name)


async def reconcile_local_media_cache_async(
    media_type: MediaType | None = None,
) -> None:
    """Rebuild local media cache indexes and enforce configured limits."""
    if media_type is None:
        for item in ("image", "video"):
            await asyncio.to_thread(local_media_cache.reconcile, item)
        return
    await asyncio.to_thread(local_media_cache.reconcile, media_type)


__all__ = [
    "LocalMediaCacheStore",
    "clear_local_media_files",
    "delete_local_media_file",
    "local_media_cache",
    "reconcile_local_media_cache_async",
    "save_local_image",
    "save_local_video",
]
