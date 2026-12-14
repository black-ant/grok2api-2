"""OpenAI-compatible API router (/v1/*).

Route implementations live in ``routes_*`` modules; this module only owns the
versioned prefix and registration order.
"""

from fastapi import APIRouter

from .routes_audio import router as audio_router
from .routes_chat import router as chat_router
from .routes_files import router as files_router
from .routes_images import router as images_router
from .routes_models import router as models_router
from .routes_responses import router as responses_router
from .routes_videos import router as videos_router

router = APIRouter(prefix="/v1")

for _sub_router in (
    models_router,
    chat_router,
    responses_router,
    images_router,
    videos_router,
    audio_router,
    files_router,
):
    router.include_router(_sub_router)

# Re-exported for callers that import the endpoint from this module.
from .routes_chat import chat_completions_endpoint  # noqa: E402

__all__ = ["chat_completions_endpoint", "router"]
